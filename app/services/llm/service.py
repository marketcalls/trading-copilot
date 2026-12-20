"""The app-wide model service: registry, scheduled refresh, tests and probes.

One instance lives on ``app.state.llm_service`` (created by the lifespan hook
in app/api/routes/llm_models.py). Phase 5 agents use:

* ``service.registry.model_for(role)`` or ``run_with_fallback(role, run)`` to
  get an Agno model for an agent role (plan first, API key fallback);
* :func:`app.services.llm.discovery.ensure_vision` before attaching an image;
* :func:`app.services.llm.usage.record_model_use` after every output.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

from sqlalchemy.orm import Session, sessionmaker

from app.db.repositories import llm_models as models_repo
from app.services.llm import bridge, discovery
from app.services.llm.base import ModelProvider, ProbeOutcome, TestOutcome
from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from app.services.llm.errors import ModelNotFoundError
from app.services.llm.listing import valid_slug
from app.services.llm.openai_key import OpenAIKeyProvider
from app.services.llm.registry import ProviderRegistry
from app.services.secrets_service import SecretsService

logger = logging.getLogger(__name__)


class LlmService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        secrets: SecretsService,
        *,
        providers: Sequence[ModelProvider] | None = None,
        scheduler: discovery.RefreshScheduler | None = None,
    ) -> None:
        self.session_factory = session_factory
        if providers is None:
            providers = (ChatGptPlanProvider(), OpenAIKeyProvider(session_factory, secrets))
        self.registry = ProviderRegistry(providers, session_factory)
        self.scheduler = scheduler or discovery.RefreshScheduler(self.refresh_all)
        # Created on first use so it binds to the running loop.
        self._refresh_lock: asyncio.Lock | None = None

    async def start(self) -> None:
        bridge.set_main_loop(asyncio.get_running_loop())
        self.scheduler.start()

    async def stop(self) -> None:
        await self.scheduler.stop()
        bridge.set_main_loop(None)

    async def refresh_all(self) -> list[discovery.RefreshResult]:
        """Refresh every provider; concurrent callers wait for one run."""
        if self._refresh_lock is None:
            self._refresh_lock = asyncio.Lock()
        async with self._refresh_lock:
            return await discovery.refresh_all(self.registry.providers, self.session_factory)

    def _provider(self, name: str) -> ModelProvider:
        provider = self.registry.get(name)
        if provider is None:
            raise ModelNotFoundError("Unknown model provider.")
        return provider

    async def _require_listed(self, provider: str, slug: str) -> None:
        def _check() -> bool:
            with self.session_factory() as db:
                row = models_repo.get(db, provider, slug)
                return row is not None and row.listed

        if not valid_slug(slug) or not await asyncio.to_thread(_check):
            raise ModelNotFoundError("That model is not in the current model list.")

    async def test(self, provider_name: str, slug: str) -> TestOutcome:
        provider = self._provider(provider_name)
        await self._require_listed(provider.name, slug)
        outcome = await provider.test_model(slug)
        await asyncio.to_thread(self._record_test, outcome)
        return outcome

    async def probe(self, provider_name: str, slug: str) -> ProbeOutcome:
        provider = self._provider(provider_name)
        await self._require_listed(provider.name, slug)
        outcome = await provider.probe_image(slug)
        await asyncio.to_thread(self._record_probe, outcome)
        return outcome

    def _record_test(self, outcome: TestOutcome) -> None:
        with self.session_factory() as db:
            discovery.record_test(db, outcome)

    def _record_probe(self, outcome: ProbeOutcome) -> None:
        with self.session_factory() as db:
            discovery.record_probe(db, outcome)
