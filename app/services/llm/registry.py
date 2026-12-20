"""Provider selection: ChatGPT plan first, OpenAI API key as the fallback.

The plan is used whenever it is signed in. The API key provider takes over
when the plan is not signed in, or when a plan request fails with an auth
error (HTTP 401 or 403: a revoked sign-in, a plan without API access). It is
never used just because the plan returned some other error, so a plan outage
does not silently start spending API credit.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from app.services.llm import discovery
from app.services.llm.agno_model import GuardedResponses
from app.services.llm.base import PROVIDER_LABELS, ModelProvider
from app.services.llm.errors import ProviderAuthError, ProviderUnavailableError

logger = logging.getLogger(__name__)


NO_PROVIDER = (
    "No model provider is set up. Sign in with ChatGPT or add an OpenAI API key in Settings."
)


@dataclass(frozen=True, slots=True)
class BoundModel:
    """An Agno model ready to run, with what it is (for model_uses records)."""

    provider: str
    slug: str
    source: str
    model: GuardedResponses

    @property
    def auth_failed(self) -> bool:
        wiring = self.model.copilot_wiring
        return bool(wiring and wiring.tap.auth_failed)


def is_auth_error(exc: BaseException) -> bool:
    if isinstance(exc, ProviderAuthError):
        return True
    status = getattr(exc, "status_code", None)
    return status in (401, 403)


class ProviderRegistry:
    def __init__(
        self, providers: Sequence[ModelProvider], session_factory: sessionmaker[Session]
    ) -> None:
        self._providers = tuple(providers)
        self._session_factory = session_factory

    @property
    def providers(self) -> tuple[ModelProvider, ...]:
        return self._providers

    def get(self, name: str) -> ModelProvider | None:
        return next((p for p in self._providers if p.name == name), None)

    async def candidates(self) -> list[ModelProvider]:
        """Providers with a usable credential, in preference order."""
        return [p for p in self._providers if await p.available()]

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

    async def model_for(self, role: str | None = None) -> BoundModel:
        """The first provider's model for ``role``. Raises ProviderUnavailableError."""
        for provider in await self.candidates():
            bound = await self.bind(provider, role)
            if bound is not None:
                return bound
        raise ProviderUnavailableError(NO_PROVIDER)

    async def run_with_fallback[T](
        self, role: str | None, run: Callable[[BoundModel], Awaitable[T]]
    ) -> T:
        """Run ``run`` on the preferred provider, falling back on auth errors only.

        ``run`` may raise, or may return after Agno reported the failure as a
        run error event; both are detected through the model's response tap.
        """
        candidates = await self.candidates()
        bound_any = False
        for index, provider in enumerate(candidates):
            bound = await self.bind(provider, role)
            if bound is None:
                continue
            bound_any = True
            has_next = index < len(candidates) - 1
            try:
                result = await run(bound)
            except Exception as exc:
                if has_next and (is_auth_error(exc) or bound.auth_failed):
                    self._log_fallback(provider)
                    continue
                raise
            if has_next and bound.auth_failed:
                self._log_fallback(provider)
                continue
            return result
        if not bound_any:
            raise ProviderUnavailableError(NO_PROVIDER)
        raise ProviderUnavailableError("Every model provider refused the request.")

    @staticmethod
    def _log_fallback(provider: ModelProvider) -> None:
        logger.warning(
            "%s refused the credential; falling back to the next provider",
            PROVIDER_LABELS.get(provider.name, provider.name),
        )
