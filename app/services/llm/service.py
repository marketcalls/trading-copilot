"""The app-wide model service: registry, scheduled refresh, tests and probes.

One instance lives on ``app.state.llm_service`` (created by the lifespan hook
in app/api/routes/llm_models.py). Phase 5 agents use:

* ``service.registry.model_for(role)`` or ``run_with_fallback(role, run)`` to
  get an Agno model for an agent role (plan first, API key fallback), and
  ``BoundModel.failure_sentence()`` to explain a failed run;
* :func:`app.services.llm.discovery.ensure_vision` before attaching an image;
* :func:`app.services.llm.usage.record_model_use` after every output.

Model lists refresh at startup, daily (sooner after a failure), right after a
successful Sign in with ChatGPT (an oauth sign-in listener) and right after an
OpenAI API key is saved (:meth:`LlmService.request_refresh`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.db.repositories import llm_models as models_repo
from app.services.llm import bridge, discovery
from app.services.llm.base import PROVIDER_PLAN, ModelProvider, ProbeOutcome, TestOutcome
from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from app.services.llm.errors import ModelNotFoundError
from app.services.llm.listing import valid_slug
from app.services.llm.openai_key import OpenAIKeyProvider
from app.services.llm.registry import ProviderRegistry
from app.services.secrets_service import SecretsService

logger = logging.getLogger(__name__)


def _add_sign_in_listener(callback: Any) -> None:
    try:
        from app.services.llm import oauth
    except ImportError:
        return
    oauth.add_sign_in_listener(callback)


def _remove_sign_in_listener(callback: Any) -> None:
    try:
        from app.services.llm import oauth
    except ImportError:
        return
    oauth.remove_sign_in_listener(callback)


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
        self.registry = ProviderRegistry(providers, session_factory, refresh=self.refresh_provider)
        self.scheduler = scheduler or discovery.RefreshScheduler(self.refresh_all)
        # Created on first use so it binds to the running loop.
        self._refresh_lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # Strong references: a task nobody holds can be garbage collected mid-run.
        self._background: set[asyncio.Task[Any]] = set()

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        bridge.set_main_loop(self._loop)
        self.scheduler.start()
        _add_sign_in_listener(self._on_signed_in)

    async def stop(self) -> None:
        _remove_sign_in_listener(self._on_signed_in)
        await self.scheduler.stop()
        tasks, self._background = list(self._background), set()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        bridge.set_main_loop(None)
        self._loop = None

    def _lock(self) -> asyncio.Lock:
        if self._refresh_lock is None:
            self._refresh_lock = asyncio.Lock()
        return self._refresh_lock

    async def refresh_all(self) -> list[discovery.RefreshResult]:
        """Refresh every provider; concurrent callers wait for one run."""
        async with self._lock():
            return await discovery.refresh_all(self.registry.providers, self.session_factory)

    async def refresh_provider(self, provider: ModelProvider) -> discovery.RefreshResult:
        """Refresh one provider's list (serialised with every other refresh)."""
        async with self._lock():
            return await discovery.refresh_provider(provider, self.session_factory)

    def request_refresh(self, provider_name: str | None = None) -> bool:
        """Refresh one provider (or all) in the background. Safe from any thread.

        Used after a sign-in finishes and after an API key is saved, so a newly
        set up provider gets its model list at once instead of within a day.

        Returns:
            False when the service is not running (nothing was scheduled).
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return False
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._spawn(provider_name)
        else:
            loop.call_soon_threadsafe(self._spawn, provider_name)
        return True

    def _spawn(self, provider_name: str | None) -> None:
        task = asyncio.get_running_loop().create_task(
            self._background_refresh(provider_name), name="llm-model-refresh-now"
        )
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _background_refresh(self, provider_name: str | None) -> None:
        try:
            provider = self.registry.get(provider_name) if provider_name else None
            if provider is not None:
                await self.refresh_provider(provider)
            else:
                await self.refresh_all()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background model refresh failed")

    def _on_signed_in(self) -> None:
        # Runs on the sign-in listener thread.
        self.request_refresh(PROVIDER_PLAN)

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
        """The text test, then (when tool support is unknown) the tool probe."""
        provider = self._provider(provider_name)
        await self._require_listed(provider.name, slug)
        outcome = await provider.test_model(slug)
        probe_tools = getattr(provider, "probe_tools", None)
        if (
            outcome.ok
            and probe_tools is not None
            and await self._tools_unknown(provider.name, slug)
        ):
            tools = await probe_tools(slug)
            outcome = replace(outcome, tools=tools.result, tools_note=tools.note)
            await asyncio.to_thread(self._record_tools, provider.name, slug, tools.result)
        await asyncio.to_thread(self._record_test, outcome)
        return outcome

    async def _tools_unknown(self, provider: str, slug: str) -> bool:
        def _check() -> bool:
            with self.session_factory() as db:
                row = models_repo.get(db, provider, slug)
                return row is not None and row.supports_tools is None

        return await asyncio.to_thread(_check)

    def _record_tools(self, provider: str, slug: str, result: str) -> None:
        with self.session_factory() as db:
            discovery.record_tool_probe(db, provider, slug, result)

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
