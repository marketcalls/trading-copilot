"""Live model discovery: merge, capabilities, default selection, notices, schedule.

Flow of one refresh for one provider:

1. ``provider.list_models()`` reads the live list (skipped when the provider
   has no credential, so a fresh install makes no network call).
2. :func:`merge_listing` upserts ``llm_models``: new slugs get ``first_seen``
   and the curated capabilities (or unknown), known slugs get ``last_seen``,
   and slugs that left the list are marked ``listed = false``, never deleted.
3. :func:`apply_default` keeps the provider's default valid. With no default
   (or a default that left the list) it picks one automatically. It never
   switches a valid default by itself: when a newly listed model would be the
   better pick, it stores a "new model available" notice instead, and the user
   switches with one click. A newly listed model that nobody knows anything
   about (not in the curated table) also gets a notice, marked "capabilities
   unknown", because a truly new model is exactly the one the table cannot
   know yet; Test model (which also runs a tool-calling probe) and Test image
   support then fill its capabilities so it can qualify for the default rule.

Default rule (:func:`pick_default`): the newest listed model that supports tool
calling and vision, newest meaning the most recent ``first_seen`` with ties
broken by server order. If none qualifies, the newest with tool calling, with a
visible warning; if tool calling is unknown everywhere, the newest model with
a stronger warning.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal

from sqlalchemy.orm import Session, sessionmaker

from app.db.models import LlmModel
from app.db.repositories import llm_models as models_repo
from app.services.llm import capabilities, selection
from app.services.llm.base import (
    PROVIDER_LABELS,
    ListedModel,
    ModelProvider,
    ProbeOutcome,
    TestOutcome,
)
from app.services.llm.errors import (
    LLMError,
    VisionNotSupportedError,
    limit_message,
    safe_message,
)
from app.services.llm.usage_limit import UsageLimitState

logger = logging.getLogger(__name__)

REFRESH_INTERVAL_SECONDS: Final = 24 * 60 * 60
REFRESH_JITTER_SECONDS: Final = 30 * 60
INITIAL_DELAY_SECONDS: Final = 5.0
# After a failed or skipped refresh: retry after 5, 15 and 60 minutes, then
# fall back to the daily interval.
RETRY_DELAYS_SECONDS: Final = (5 * 60.0, 15 * 60.0, 60 * 60.0)
NOTE_LENGTH: Final = 300

Tier = Literal["tools_vision", "tools_only", "unknown_capabilities"]


# Merge.


@dataclass(frozen=True, slots=True)
class MergeResult:
    provider: str
    count: int
    new_slugs: tuple[str, ...]
    removed_slugs: tuple[str, ...]
    first_population: bool


def _apply_curated(row: LlmModel) -> None:
    curated = capabilities.lookup(row.provider, row.slug)
    if curated is None or not curated.known:
        return
    row.supports_tools = curated.supports_tools
    row.supports_reasoning = curated.supports_reasoning
    row.context_length = curated.context_length
    if curated.supports_vision is not None:
        row.supports_vision = curated.supports_vision
    row.capability_source = "curated"


def merge_listing(
    db: Session, provider: str, listed: Sequence[ListedModel], now: datetime
) -> MergeResult:
    """Upsert one provider's live list into ``llm_models``. Does not commit."""
    existing = {row.slug: row for row in models_repo.list_for(db, provider)}
    first_population = not existing
    seen: set[str] = set()
    new_slugs: list[str] = []
    for item in listed:
        seen.add(item.slug)
        row = existing.get(item.slug)
        if row is None:
            row = LlmModel(
                provider=provider,
                slug=item.slug,
                display_name=item.display_name,
                server_order=item.server_order,
                listed=True,
                capability_source="unknown",
                vision_probe="unknown",
                first_seen=now,
                last_seen=now,
            )
            _apply_curated(row)
            models_repo.add(db, row)
            new_slugs.append(item.slug)
        else:
            row.display_name = item.display_name
            row.server_order = item.server_order
            row.listed = True
            row.last_seen = now
            _apply_curated(row)
    removed = [slug for slug, row in existing.items() if slug not in seen and row.listed]
    for slug in removed:
        existing[slug].listed = False
    db.flush()
    return MergeResult(
        provider=provider,
        count=len(seen),
        new_slugs=() if first_population else tuple(new_slugs),
        removed_slugs=tuple(removed),
        first_population=first_population,
    )


# Default selection.


@dataclass(frozen=True, slots=True)
class DefaultPick:
    slug: str | None
    tier: Tier | None
    warning: str | None


def _newest_first(row: LlmModel) -> tuple[float, int, str]:
    return (-row.first_seen.timestamp(), row.server_order, row.slug)


def pick_default(rows: Sequence[LlmModel]) -> DefaultPick:
    """The automatic default among listed rows (see the module docstring)."""
    listed = sorted((row for row in rows if row.listed), key=_newest_first)
    for row in listed:
        if row.supports_tools is True and row.effective_vision is True:
            return DefaultPick(row.slug, "tools_vision", None)
    for row in listed:
        if row.supports_tools is True:
            return DefaultPick(
                row.slug,
                "tools_only",
                f"No listed model is known to accept images, so {row.slug} (tool calling only) "
                "was chosen. Chart screenshots need a vision model: run Test image support.",
            )
    for row in listed:
        if row.supports_tools is None:
            return DefaultPick(
                row.slug,
                "unknown_capabilities",
                f"The capabilities of the listed models are unknown, so {row.slug} was chosen. "
                "Run Test model and Test image support to check it.",
            )
    return DefaultPick(None, None, "No listed model supports tool calling.")


def _vision_warning(row: LlmModel) -> str | None:
    """A warning about a kept default that is not known to accept images."""
    if row.effective_vision is True:
        return None
    state = (
        "did not pass the image test"
        if row.vision_probe == "failed"
        else ("is not known to accept images")
    )
    return (
        f"The default model {row.slug} {state}. Chart screenshots need a vision model: run "
        "Test image support, or choose a model that accepts images."
    )


def _store_notice(
    db: Session, provider: str, row: LlmModel, current_slug: str, now: datetime, *, unknown: bool
) -> None:
    pending = selection.notice(db, provider)
    if unknown and pending is not None and not pending.capabilities_unknown:
        # A pending notice about a model known to be better wins over one
        # about a model nobody knows yet.
        return
    selection.set_notice(
        db,
        selection.ModelNotice(
            provider=provider,
            slug=row.slug,
            display_name=row.display_name,
            current_slug=current_slug,
            created_at=now,
            capabilities_unknown=unknown,
        ),
    )


def _maybe_notice(
    db: Session,
    provider: str,
    listed: dict[str, LlmModel],
    current_slug: str,
    pick: DefaultPick,
    merge: MergeResult,
    now: datetime,
) -> None:
    """File a "new model available" notice for this provider when one is due."""
    if pick.slug and pick.slug != current_slug and pick.slug in merge.new_slugs:
        row = listed[pick.slug]
        # The pick can itself be a model nobody has tested yet (the
        # unknown_capabilities tier); say so rather than imply it is better.
        unknown = row.supports_tools is None or pick.tier == "unknown_capabilities"
        _store_notice(db, provider, row, current_slug, now, unknown=unknown)
        return
    current_row = listed[current_slug]
    unknown = sorted(
        (
            listed[slug]
            for slug in merge.new_slugs
            if slug in listed
            and slug != current_slug
            and listed[slug].supports_tools is None
            and listed[slug].first_seen > current_row.first_seen
        ),
        key=_newest_first,
    )
    if unknown:
        _store_notice(db, provider, unknown[0], current_slug, now, unknown=True)


def apply_default(
    db: Session, provider: str, merge: MergeResult, now: datetime
) -> tuple[DefaultPick, str | None]:
    """Keep the provider default valid; returns the pick and a warning for the user.

    The pick's own warning is shown only when the pick became the default.
    When a valid default is kept, any warning is about that default.
    """
    rows = models_repo.list_for(db, provider)
    listed = {row.slug: row for row in rows if row.listed}
    pick = pick_default(rows)
    current = selection.default_for(db, provider)
    if current is None or current.slug not in listed:
        if pick.slug is not None:
            selection.set_default(db, provider, pick.slug, auto=True)
        else:
            selection.clear_default(db, provider)
        note: str | None = None
        if current is not None:
            note = f"The default model {current.slug} is no longer listed"
            note += f"; switched to {pick.slug}." if pick.slug else "."
        return pick, " ".join(text for text in (note, pick.warning) if text) or None
    _maybe_notice(db, provider, listed, current.slug, pick, merge, now)
    return pick, _vision_warning(listed[current.slug])


# Refresh.


@dataclass(frozen=True, slots=True)
class RefreshResult:
    provider: str
    ok: bool
    skipped: bool = False
    count: int = 0
    new_slugs: tuple[str, ...] = ()
    message: str | None = None
    warning: str | None = None


def _persist_refresh(
    session_factory: sessionmaker[Session], provider: str, listed: list[ListedModel]
) -> RefreshResult:
    now = datetime.now(UTC)
    with session_factory() as db:
        merge = merge_listing(db, provider, listed, now)
        _pick, warning = apply_default(db, provider, merge, now)
        selection.set_refresh_status(
            db,
            provider,
            selection.RefreshStatus(
                at=now,
                ok=True,
                count=merge.count,
                warning=warning,
                new_slugs=list(merge.new_slugs),
            ),
        )
        db.commit()
    if merge.new_slugs:
        logger.info("%s lists new models: %s", provider, ", ".join(merge.new_slugs))
    return RefreshResult(
        provider=provider,
        ok=True,
        count=merge.count,
        new_slugs=merge.new_slugs,
        warning=warning,
    )


def _persist_failure(
    session_factory: sessionmaker[Session], provider: str, message: str
) -> RefreshResult:
    with session_factory() as db:
        selection.set_refresh_status(
            db, provider, selection.RefreshStatus(at=datetime.now(UTC), ok=False, message=message)
        )
        db.commit()
    return RefreshResult(provider=provider, ok=False, message=message)


async def refresh_provider(
    provider: ModelProvider, session_factory: sessionmaker[Session]
) -> RefreshResult:
    """Refresh one provider's list. Never raises for provider problems."""
    label = PROVIDER_LABELS.get(provider.name, provider.name)
    if not await provider.available():
        return RefreshResult(
            provider=provider.name, ok=False, skipped=True, message=f"{label} is not set up."
        )
    try:
        listed = await provider.list_models()
    except LLMError as exc:
        message = safe_message(exc)
        # The plan's usage limit gets the app's sentence (not the upstream
        # text written for a developer), and the provider's badge shows it.
        state = getattr(provider, "usage_limit", None)
        info = state.active() if isinstance(state, UsageLimitState) else None
        limited = limit_message(message, info.retry_at if info is not None else None)
        if limited is not None:
            if isinstance(state, UsageLimitState) and info is None:
                state.hit(None)
            message = limited
        logger.warning("%s model list refresh failed: %s", label, message)
        return await asyncio.to_thread(_persist_failure, session_factory, provider.name, message)
    if not listed:
        message = f"{label} returned an empty model list; the cached list was kept."
        return await asyncio.to_thread(_persist_failure, session_factory, provider.name, message)
    return await asyncio.to_thread(_persist_refresh, session_factory, provider.name, listed)


async def refresh_all(
    providers: Sequence[ModelProvider], session_factory: sessionmaker[Session]
) -> list[RefreshResult]:
    results: list[RefreshResult] = []
    for provider in providers:
        try:
            results.append(await refresh_provider(provider, session_factory))
        except Exception:
            # One broken provider must not stop the other from refreshing.
            logger.exception("Model refresh for %s failed", provider.name)
            results.append(RefreshResult(provider=provider.name, ok=False, message="failed"))
    return results


# Test and probe results.


def record_test(db: Session, outcome: TestOutcome) -> None:
    row = models_repo.get(db, outcome.provider, outcome.slug)
    if row is None:
        return
    row.last_test_ok = outcome.ok
    row.last_test_at = datetime.now(UTC)
    row.last_test_latency_ms = outcome.latency_ms
    note = outcome.first_words if outcome.ok else (outcome.error or "")
    row.last_test_note = safe_message(note, limit=NOTE_LENGTH) or None
    db.commit()


def record_probe(db: Session, outcome: ProbeOutcome) -> None:
    """Store the probe result; a definite result fills an unknown vision flag.

    An inconclusive run ("unknown": a timeout, a rate limit, a refusal that
    was not about the image) never replaces an earlier definite result,
    because image gating trusts the probe over the table: losing a "failed"
    would let images through to a model shown to refuse them. It only updates
    the note, which then says the latest attempt was inconclusive.
    """
    row = models_repo.get(db, outcome.provider, outcome.slug)
    if row is None:
        return
    parts = [f"expected {outcome.expected}" if outcome.expected else ""]
    if outcome.answer:
        parts.append(f"answered {outcome.answer}")
    if outcome.error:
        parts.append(outcome.error)
    note = "; ".join(p for p in parts if p)
    keep_definite = outcome.result == "unknown" and row.vision_probe in ("passed", "failed")
    if keep_definite:
        stamp = outcome.probed_at.strftime("%Y-%m-%d %H:%M UTC")
        note = f"Latest test {stamp} was inconclusive; the earlier result is kept. {note}"
    else:
        row.vision_probe = outcome.result
        row.probed_at = outcome.probed_at
    row.probe_note = safe_message(note, limit=NOTE_LENGTH) or None
    if outcome.result in ("passed", "failed") and row.supports_vision is None:
        row.supports_vision = outcome.result == "passed"
        if row.capability_source == "unknown":
            row.capability_source = "probe"
    db.commit()


def record_tool_probe(db: Session, provider: str, slug: str, result: str) -> None:
    """A definite tool probe result fills an unknown tool calling flag."""
    row = models_repo.get(db, provider, slug)
    if row is None or result not in ("passed", "failed") or row.supports_tools is not None:
        return
    row.supports_tools = result == "passed"
    if row.capability_source == "unknown":
        row.capability_source = "probe"
    db.commit()


# Resolution for agents.


@dataclass(frozen=True, slots=True)
class Resolution:
    provider: str
    slug: str
    source: Literal["override", "default", "auto"]
    row: LlmModel | None = field(default=None, compare=False)


def resolve(db: Session, provider: str, role: str | None = None) -> Resolution | None:
    """The model an agent role should use on ``provider``, or None if none is known."""
    rows = {row.slug: row for row in models_repo.list_for(db, provider, listed_only=True)}
    if role is not None:
        override = selection.overrides(db).get(role)
        if override and override.provider == provider and override.slug in rows:
            return Resolution(provider, override.slug, "override", rows[override.slug])
    current = selection.default_for(db, provider)
    if current and current.slug in rows:
        return Resolution(provider, current.slug, "default", rows[current.slug])
    pick = pick_default(list(rows.values()))
    if pick.slug is not None:
        return Resolution(provider, pick.slug, "auto", rows[pick.slug])
    return None


@dataclass(frozen=True, slots=True)
class VisionGate:
    allowed: bool
    slug: str
    warning: str | None = None
    suggestion: str | None = None


def vision_gate(db: Session, provider: str, slug: str) -> VisionGate:
    """Whether an image may be attached for ``slug``.

    Allowed only when vision is known true (a passed probe, or the table says
    so and no probe failed). Otherwise the caller must warn and offer the
    suggestion; it must never drop the image silently.
    """
    rows = models_repo.list_for(db, provider, listed_only=True)
    row = next((r for r in rows if r.slug == slug), None)
    if row is not None and row.effective_vision is True:
        return VisionGate(allowed=True, slug=slug)
    candidates = [r for r in rows if r.effective_vision is True and r.slug != slug]
    pick = pick_default(candidates)
    suggestion = pick.slug if pick.tier == "tools_vision" else None
    state = "is not known to accept images"
    if row is not None and row.vision_probe == "failed":
        state = "did not pass the image test"
    warning = f"{slug} {state}. The image was not sent."
    warning += f" Switch to {suggestion} to include it." if suggestion else ""
    return VisionGate(allowed=False, slug=slug, warning=warning, suggestion=suggestion)


def ensure_vision(db: Session, provider: str, slug: str) -> None:
    """Raise VisionNotSupportedError (with a suggestion) unless images are allowed."""
    gate = vision_gate(db, provider, slug)
    if not gate.allowed:
        raise VisionNotSupportedError(gate.warning or "", slug=slug, suggestion=gate.suggestion)


# Schedule.


def needs_retry(results: Any) -> bool:
    """True when a refresh left a provider failed or skipped."""
    if not isinstance(results, list):
        return False
    return any(isinstance(r, RefreshResult) and not r.ok for r in results)


class RefreshScheduler:
    """Refresh shortly after startup, then once a day with jitter.

    The first run waits a few seconds so startup is never slowed by the
    network, and the jitter keeps many installs from asking at the same
    minute. After a run that left a provider failed or skipped it retries
    sooner (:data:`RETRY_DELAYS_SECONDS`) before the daily interval, so a boot
    without network does not leave the lists stale for a day. ``stop()``
    cancels the task on shutdown.
    """

    def __init__(
        self,
        refresh: Callable[[], Awaitable[Any]],
        *,
        initial_delay: float = INITIAL_DELAY_SECONDS,
        interval: float = REFRESH_INTERVAL_SECONDS,
        jitter: float = REFRESH_JITTER_SECONDS,
        retry_delays: Sequence[float] = RETRY_DELAYS_SECONDS,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self._refresh = refresh
        self._initial_delay = initial_delay
        self._interval = interval
        self._jitter = jitter
        self._retry_delays = tuple(retry_delays)
        self._retries = 0
        self._sleep = sleep
        self._uniform = uniform
        self._task: asyncio.Task[None] | None = None
        self.runs = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if not self.running:
            self._task = asyncio.create_task(self._loop(), name="llm-model-refresh")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def next_delay(self, *, retry: bool = False) -> float:
        """Seconds to the next run: a retry step after a bad run, else a day."""
        if retry and self._retries < len(self._retry_delays):
            delay = self._retry_delays[self._retries]
            self._retries += 1
            return delay
        if not retry:
            self._retries = 0
        return self._interval + self._uniform(0.0, self._jitter)

    async def _loop(self) -> None:
        await self._sleep(self._initial_delay)
        while True:
            retry = False
            try:
                retry = needs_retry(await self._refresh())
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduled model refresh failed")
                retry = True
            self.runs += 1
            await self._sleep(self.next_delay(retry=retry))
