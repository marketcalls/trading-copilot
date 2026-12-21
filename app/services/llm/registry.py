"""Provider selection: ChatGPT plan first, OpenAI API key as the fallback.

The plan is used whenever a sign-in with plan usage is saved. The API key
provider takes over only when the plan is not signed in at all, or when a plan
request fails with an auth error (an upstream 401, or the local "not signed
in" refusal after ChatGPT ended the sign-in). It is never used because of any
other plan problem, so a plan outage does not silently start spending API
credit:

* a renewal that failed for a network or issuer outage keeps the plan
  available; its requests get a local 503 and nothing falls back;
* a plan 403 means "this plan will not run this model", so it is surfaced
  with advice to choose another model, not retried on the key;
* a provider whose model list is empty is refreshed once; if it is still
  empty, a clear "refresh models" error is raised instead of moving on.

Which statuses count as an auth failure is the provider's policy
(``TransportPolicy.auth_statuses``).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.services.llm import discovery, selection
from app.services.llm.agno_model import GuardedResponses
from app.services.llm.base import PROVIDER_LABELS, ModelProvider
from app.services.llm.errors import ProviderAuthError, ProviderUnavailableError, explain_failure
from app.services.llm.transport import DEFAULT_AUTH_STATUSES
from app.services.llm.usage_limit import UsageLimitState

logger = logging.getLogger(__name__)


NO_PROVIDER = (
    "No model provider is set up. Sign in with ChatGPT or add an OpenAI API key in Settings."
)
ALL_REFUSED = "Every model provider refused the request."

Refresher = Callable[[ModelProvider], Awaitable[Any]]


def no_models_message(provider: ModelProvider) -> str:
    label = PROVIDER_LABELS.get(provider.name, provider.name)
    return (
        f"{label} is set up but has no models listed yet. Open Settings, Models and press "
        "Refresh models."
    )


@dataclass(frozen=True, slots=True)
class BoundModel:
    """An Agno model ready to run, with what it is (for model_uses records)."""

    provider: str
    slug: str
    source: str
    model: GuardedResponses

    @property
    def auth_statuses(self) -> frozenset[int]:
        wiring = self.model.copilot_wiring
        return wiring.policy.auth_statuses if wiring else DEFAULT_AUTH_STATUSES

    @property
    def auth_failed(self) -> bool:
        wiring = self.model.copilot_wiring
        return bool(wiring and wiring.tap.auth_failed)

    def failure_sentence(self) -> str | None:
        """What went wrong with the last failed request, for the user, or None.

        Agno keeps only the message of a failed streamed run; this adds the
        status, the plan error code and its advice from the response tap.
        """
        wiring = self.model.copilot_wiring
        if wiring is None or not wiring.tap.has_error:
            return None
        return explain_failure(
            wiring.tap.last_status,
            wiring.tap.last_error_code,
            None,
            plan=wiring.policy.plan_errors,
            retry_at=wiring.tap.last_retry_at,
        )


def _limit_active(provider: ModelProvider) -> bool:
    state = getattr(provider, "usage_limit", None)
    return isinstance(state, UsageLimitState) and state.active() is not None


def is_auth_error(exc: BaseException, statuses: frozenset[int] = DEFAULT_AUTH_STATUSES) -> bool:
    if isinstance(exc, ProviderAuthError):
        return True
    status = getattr(exc, "status_code", None)
    return status in statuses


class ProviderRegistry:
    def __init__(
        self,
        providers: Sequence[ModelProvider],
        session_factory: sessionmaker[Session],
        *,
        refresh: Refresher | None = None,
    ) -> None:
        self._providers = tuple(providers)
        self._session_factory = session_factory
        self._refresh = refresh

    @property
    def providers(self) -> tuple[ModelProvider, ...]:
        return self._providers

    def get(self, name: str) -> ModelProvider | None:
        return next((p for p in self._providers if p.name == name), None)

    async def candidates(self) -> list[ModelProvider]:
        """Providers with a credential set up, in preference order.

        A provider whose usage limit is in force (the plan's) is skipped only
        when the user chose "use my OpenAI API key while the plan limit is in
        force" on Settings > Models and another provider is set up; without
        that choice the plan is still tried and its limit is reported.
        """
        ready = [p for p in self._providers if await p.available()]
        limited = [p for p in ready if _limit_active(p)]
        if not limited or len(limited) == len(ready):
            return ready

        def _opted_in() -> bool:
            with self._session_factory() as db:
                return selection.limit_fallback(db)

        if not await asyncio.to_thread(_opted_in):
            return ready
        kept = [p for p in ready if p not in limited]
        for provider in limited:
            logger.warning(
                "%s has reached its usage limit; using the next provider as the user chose",
                getattr(provider, "label", provider.name),
            )
        return kept

    async def active(self) -> ModelProvider | None:
        for provider in self._providers:
            if await provider.available():
                return provider
        return None

    async def bind(self, provider: ModelProvider, role: str | None = None) -> BoundModel | None:
        """The model ``role`` should use on ``provider``, or None if none is listed."""

        def _resolve() -> discovery.Resolution | None:
            with self._session_factory() as db:
                return discovery.resolve(db, provider.name, role)

        resolution = await asyncio.to_thread(_resolve)
        if resolution is None:
            return None
        return BoundModel(
            provider=provider.name,
            slug=resolution.slug,
            source=resolution.source,
            model=provider.build_agno_model(resolution.slug, role),
        )

    async def bind_or_refresh(self, provider: ModelProvider, role: str | None = None) -> BoundModel:
        """Bind, refreshing the provider's list once if it is empty.

        Raises:
            ProviderUnavailableError: The list is still empty; the message says
                to refresh models. Never a silent move to the next provider.
        """
        bound = await self.bind(provider, role)
        if bound is None and self._refresh is not None:
            try:
                await self._refresh(provider)
            except Exception:
                logger.exception("Refreshing the %s model list failed", provider.name)
            bound = await self.bind(provider, role)
        if bound is None:
            raise ProviderUnavailableError(no_models_message(provider))
        return bound

    async def model_for(self, role: str | None = None) -> BoundModel:
        """The preferred provider's model for ``role``. Raises ProviderUnavailableError."""
        candidates = await self.candidates()
        if not candidates:
            raise ProviderUnavailableError(NO_PROVIDER)
        return await self.bind_or_refresh(candidates[0], role)

    async def run_with_fallback[T](
        self, role: str | None, run: Callable[[BoundModel], Awaitable[T]]
    ) -> T:
        """Run ``run`` on the preferred provider, falling back on auth errors only.

        ``run`` may raise, or may return after Agno reported the failure as a
        run error event; both are detected through the model's response tap.
        For any other failure use :meth:`BoundModel.failure_sentence` to tell
        the user what happened.
        """
        candidates = await self.candidates()
        if not candidates:
            raise ProviderUnavailableError(NO_PROVIDER)
        for index, provider in enumerate(candidates):
            bound = await self.bind_or_refresh(provider, role)
            has_next = index < len(candidates) - 1
            try:
                result = await run(bound)
            except Exception as exc:
                if has_next and (is_auth_error(exc, bound.auth_statuses) or bound.auth_failed):
                    self._log_fallback(provider)
                    continue
                raise
            if has_next and bound.auth_failed:
                self._log_fallback(provider)
                continue
            return result
        raise ProviderUnavailableError(ALL_REFUSED)

    @staticmethod
    def _log_fallback(provider: ModelProvider) -> None:
        logger.warning(
            "%s refused the credential; falling back to the next provider",
            PROVIDER_LABELS.get(provider.name, provider.name),
        )
