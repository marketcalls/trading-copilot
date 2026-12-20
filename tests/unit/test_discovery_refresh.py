"""Refresh flow against the fake server, resolution, vision gating and the daily task."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.db.repositories import llm_models as models_repo
from app.services.llm import capabilities, discovery, selection
from app.services.llm.base import PROVIDER_KEY, PROVIDER_PLAN, ProbeOutcome, TestOutcome
from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from app.services.llm.errors import VisionNotSupportedError
from tests.fakes.fake_responses import FakeResponses, StaticCredential

TOKEN = "fake-plan-token-refresh"


@pytest.fixture
def curated(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, capabilities.Capabilities]]:
    table = {
        PROVIDER_PLAN: {
            "plan-alpha": capabilities.Capabilities(False, True, True, 100_000),
            "plan-beta": capabilities.Capabilities(True, True, True, 200_000),
        }
    }
    monkeypatch.setattr(capabilities, "curated_table", lambda: table)
    return table


def _provider(fake: FakeResponses, token: str | None = TOKEN) -> ChatGptPlanProvider:
    return ChatGptPlanProvider(
        credential=StaticCredential(token), async_inner=fake.async_transport()
    )


def test_refresh_stores_models_and_picks_a_default(
    session_factory: sessionmaker[Session], curated: object
) -> None:
    fake = FakeResponses()
    result = asyncio.run(discovery.refresh_provider(_provider(fake), session_factory))
    assert result.ok and result.count == 2 and result.new_slugs == ()
    with session_factory() as db:
        rows = models_repo.list_for(db, PROVIDER_PLAN)
        assert [r.slug for r in rows] == ["plan-alpha", "plan-beta"]  # hidden entry skipped
        choice = selection.default_for(db, PROVIDER_PLAN)
        assert choice is not None and choice.slug == "plan-beta"  # tools and vision
        status = selection.refresh_status(db)[PROVIDER_PLAN]
        assert status.ok and status.count == 2


def test_refresh_detects_a_new_model_and_raises_a_notice(
    session_factory: sessionmaker[Session], curated: dict[str, dict[str, object]]
) -> None:
    fake = FakeResponses()
    asyncio.run(discovery.refresh_provider(_provider(fake), session_factory))
    curated[PROVIDER_PLAN]["plan-gamma"] = capabilities.Capabilities(True, True, True, 1)
    fake.models.insert(0, {"slug": "plan-gamma", "display_name": "Gamma", "visibility": "list"})
    result = asyncio.run(discovery.refresh_provider(_provider(fake), session_factory))
    assert result.new_slugs == ("plan-gamma",)
    with session_factory() as db:
        notice = selection.notice(db)
        assert notice is not None and notice.slug == "plan-gamma"
        assert notice.display_name == "Gamma"
        assert selection.default_for(db, PROVIDER_PLAN).slug == "plan-beta"  # type: ignore[union-attr]
        assert selection.refresh_status(db)[PROVIDER_PLAN].new_slugs == ["plan-gamma"]


def test_unavailable_provider_is_skipped_without_network(
    session_factory: sessionmaker[Session],
) -> None:
    fake = FakeResponses()
    result = asyncio.run(discovery.refresh_provider(_provider(fake, None), session_factory))
    assert result.skipped and not result.ok
    assert fake.requests == []


def test_list_failure_is_recorded_and_keeps_the_cache(
    session_factory: sessionmaker[Session], curated: object
) -> None:
    fake = FakeResponses()
    asyncio.run(discovery.refresh_provider(_provider(fake), session_factory))
    fake.models_status = 503
    result = asyncio.run(discovery.refresh_provider(_provider(fake), session_factory))
    assert not result.ok and result.message and "503" in result.message
    assert TOKEN not in result.message
    with session_factory() as db:
        assert len(models_repo.list_for(db, PROVIDER_PLAN, listed_only=True)) == 2
        assert selection.refresh_status(db)[PROVIDER_PLAN].ok is False


def test_auth_refusal_of_the_list_is_reported(session_factory: sessionmaker[Session]) -> None:
    fake = FakeResponses(tokens={"some-other-token"})
    result = asyncio.run(discovery.refresh_provider(_provider(fake), session_factory))
    assert not result.ok and result.message and "refused" in result.message


def test_empty_list_keeps_the_cache(
    session_factory: sessionmaker[Session], curated: object
) -> None:
    fake = FakeResponses()
    asyncio.run(discovery.refresh_provider(_provider(fake), session_factory))
    fake.models = []
    result = asyncio.run(discovery.refresh_provider(_provider(fake), session_factory))
    assert not result.ok
    with session_factory() as db:
        assert len(models_repo.list_for(db, PROVIDER_PLAN, listed_only=True)) == 2


def test_refresh_all_survives_a_broken_provider(session_factory: sessionmaker[Session]) -> None:
    class Broken:
        name = PROVIDER_KEY

        async def available(self) -> bool:
            raise RuntimeError("boom")

    fake = FakeResponses()
    results = asyncio.run(
        discovery.refresh_all([Broken(), _provider(fake)], session_factory)  # type: ignore[list-item]
    )
    assert [r.provider for r in results] == [PROVIDER_KEY, PROVIDER_PLAN]
    assert results[1].ok


# Resolution and overrides.


def _seed(session_factory: sessionmaker[Session]) -> None:
    asyncio.run(discovery.refresh_provider(_provider(FakeResponses()), session_factory))


def test_resolve_uses_override_then_default(
    session_factory: sessionmaker[Session], curated: object
) -> None:
    _seed(session_factory)
    with session_factory() as db:
        assert discovery.resolve(db, PROVIDER_PLAN, "analyst").slug == "plan-beta"  # type: ignore[union-attr]
        selection.set_override(db, "analyst", PROVIDER_PLAN, "plan-alpha")
        db.commit()
        resolved = discovery.resolve(db, PROVIDER_PLAN, "analyst")
        assert resolved is not None and (resolved.slug, resolved.source) == (
            "plan-alpha",
            "override",
        )
        # Another role, and the same role on another provider, use the default.
        assert discovery.resolve(db, PROVIDER_PLAN, "research").slug == "plan-beta"  # type: ignore[union-attr]
        assert discovery.resolve(db, PROVIDER_KEY, "analyst") is None
        selection.set_override(db, "analyst", PROVIDER_PLAN, None)
        db.commit()
        assert discovery.resolve(db, PROVIDER_PLAN, "analyst").source == "default"  # type: ignore[union-attr]


def test_override_rejects_unknown_roles(db: Session) -> None:
    with pytest.raises(ValueError, match="role"):
        selection.set_override(db, "trader", PROVIDER_PLAN, "x")


def test_vision_gate_warns_and_suggests(
    session_factory: sessionmaker[Session], curated: object
) -> None:
    _seed(session_factory)
    with session_factory() as db:
        assert discovery.vision_gate(db, PROVIDER_PLAN, "plan-beta").allowed
        gate = discovery.vision_gate(db, PROVIDER_PLAN, "plan-alpha")
        assert not gate.allowed and gate.suggestion == "plan-beta"
        assert gate.warning and "plan-alpha" in gate.warning and "plan-beta" in gate.warning
        with pytest.raises(VisionNotSupportedError) as info:
            discovery.ensure_vision(db, PROVIDER_PLAN, "plan-alpha")
        assert info.value.suggestion == "plan-beta"


def test_probe_results_drive_the_gate(
    session_factory: sessionmaker[Session], curated: object
) -> None:
    _seed(session_factory)
    now = datetime.now(UTC)
    with session_factory() as db:
        discovery.record_probe(
            db, ProbeOutcome(PROVIDER_PLAN, "plan-beta", "failed", now, "red 3", "blue 3")
        )
        discovery.record_probe(db, ProbeOutcome(PROVIDER_PLAN, "plan-alpha", "passed", now))
        db.expire_all()
        beta = models_repo.get(db, PROVIDER_PLAN, "plan-beta")
        assert beta is not None and beta.vision_probe == "failed" and beta.probed_at == now
        assert beta.supports_vision is True  # the curated flag stays; the probe wins
        assert beta.probe_note and "red 3" in beta.probe_note
        assert not discovery.vision_gate(db, PROVIDER_PLAN, "plan-beta").allowed
        assert discovery.vision_gate(db, PROVIDER_PLAN, "plan-alpha").allowed


def test_probe_fills_an_unknown_vision_flag(session_factory: sessionmaker[Session]) -> None:
    _seed(session_factory)  # no curated entries: everything unknown
    with session_factory() as db:
        discovery.record_probe(
            db, ProbeOutcome(PROVIDER_PLAN, "plan-alpha", "passed", datetime.now(UTC))
        )
        row = models_repo.get(db, PROVIDER_PLAN, "plan-alpha")
        assert row is not None and row.supports_vision is True
        assert row.capability_source == "probe"


def test_record_test_stores_latency_and_note(session_factory: sessionmaker[Session]) -> None:
    _seed(session_factory)
    with session_factory() as db:
        discovery.record_test(
            db, TestOutcome(True, PROVIDER_PLAN, "plan-alpha", 120, 80, "ready to go")
        )
        row = models_repo.get(db, PROVIDER_PLAN, "plan-alpha")
        assert row is not None and row.last_test_ok and row.last_test_latency_ms == 120
        assert row.last_test_note == "ready to go"


# The daily task.


def test_scheduler_runs_at_start_then_daily_with_jitter() -> None:
    sleeps: list[float] = []
    calls: list[int] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) > 3:
            raise asyncio.CancelledError
        await asyncio.sleep(0)

    async def refresh() -> None:
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("a failed refresh must not stop the schedule")

    async def run() -> discovery.RefreshScheduler:
        scheduler = discovery.RefreshScheduler(
            refresh,
            initial_delay=2.0,
            interval=100.0,
            jitter=10.0,
            retry_delays=(5.0,),
            sleep=fake_sleep,
            uniform=lambda low, high: high,
        )
        scheduler.start()
        assert scheduler.running
        task = scheduler._task
        assert task is not None
        with pytest.raises(asyncio.CancelledError):
            await task
        return scheduler

    scheduler = asyncio.run(run())
    assert sleeps[0] == 2.0
    # The failed second run is retried sooner, then the daily interval resumes.
    assert sleeps[1:] == [110.0, 5.0, 110.0]
    assert len(calls) == 3 and scheduler.runs == 3


def test_scheduler_retries_a_failed_or_skipped_refresh_with_backoff() -> None:
    sleeps: list[float] = []
    outcomes = [
        [discovery.RefreshResult(provider="chatgpt_plan", ok=False, message="down")],
        [discovery.RefreshResult(provider="chatgpt_plan", ok=False, skipped=True)],
        [discovery.RefreshResult(provider="chatgpt_plan", ok=False, message="down")],
        [discovery.RefreshResult(provider="chatgpt_plan", ok=False, message="down")],
        [discovery.RefreshResult(provider="chatgpt_plan", ok=True, count=2)],
        [discovery.RefreshResult(provider="chatgpt_plan", ok=False, message="down")],
    ]

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) > len(outcomes):
            raise asyncio.CancelledError
        await asyncio.sleep(0)

    async def refresh() -> list[discovery.RefreshResult]:
        return outcomes[len(sleeps) - 1]

    async def run() -> None:
        scheduler = discovery.RefreshScheduler(
            refresh,
            initial_delay=1.0,
            interval=1000.0,
            jitter=0.0,
            sleep=fake_sleep,
            uniform=lambda low, high: low,
        )
        scheduler.start()
        with pytest.raises(asyncio.CancelledError):
            await scheduler._task  # type: ignore[misc]

    asyncio.run(run())
    retry = list(discovery.RETRY_DELAYS_SECONDS)
    # Three retries (5, 15, 60 minutes), then daily; a success resets the steps.
    assert sleeps == [1.0, *retry, 1000.0, 1000.0, retry[0]]


def test_needs_retry() -> None:
    ok = discovery.RefreshResult(provider="openai_key", ok=True)
    bad = discovery.RefreshResult(provider="openai_key", ok=False)
    assert discovery.needs_retry([ok, bad])
    assert not discovery.needs_retry([ok])
    assert not discovery.needs_retry(None)


def test_scheduler_stop_cancels_the_task() -> None:
    async def run() -> bool:
        scheduler = discovery.RefreshScheduler(lambda: asyncio.sleep(0), initial_delay=3600)
        scheduler.start()
        await asyncio.sleep(0)
        await scheduler.stop()
        await scheduler.stop()  # idempotent
        return scheduler.running

    assert asyncio.run(run()) is False


def test_jitter_stays_within_bounds() -> None:
    scheduler = discovery.RefreshScheduler(lambda: asyncio.sleep(0))
    for _ in range(50):
        delay = scheduler.next_delay()
        assert delay >= discovery.REFRESH_INTERVAL_SECONDS
        assert delay <= discovery.REFRESH_INTERVAL_SECONDS + discovery.REFRESH_JITTER_SECONDS


# An inconclusive probe never wipes out a definite result (fix 16).


@pytest.mark.parametrize("earlier", ["passed", "failed"])
def test_an_unknown_probe_keeps_the_earlier_definite_result(
    session_factory: sessionmaker[Session], curated: object, earlier: str
) -> None:
    _seed(session_factory)
    first = datetime(2026, 12, 1, tzinfo=UTC)
    second = datetime(2026, 12, 2, tzinfo=UTC)
    with session_factory() as db:
        discovery.record_probe(db, ProbeOutcome(PROVIDER_PLAN, "plan-beta", earlier, first))
        allowed = discovery.vision_gate(db, PROVIDER_PLAN, "plan-beta").allowed
        discovery.record_probe(
            db,
            ProbeOutcome(PROVIDER_PLAN, "plan-beta", "unknown", second, error="HTTP 429: busy"),
        )
        db.expire_all()
        row = models_repo.get(db, PROVIDER_PLAN, "plan-beta")
        assert row is not None and row.vision_probe == earlier
        assert row.probed_at is not None and row.probed_at.replace(tzinfo=UTC) == first
        assert row.probe_note and "inconclusive" in row.probe_note and "429" in row.probe_note
        assert discovery.vision_gate(db, PROVIDER_PLAN, "plan-beta").allowed is allowed


def test_an_unknown_probe_is_stored_when_nothing_is_known(
    session_factory: sessionmaker[Session], curated: object
) -> None:
    _seed(session_factory)
    with session_factory() as db:
        discovery.record_probe(
            db,
            ProbeOutcome(PROVIDER_PLAN, "plan-alpha", "unknown", datetime.now(UTC), error="x"),
        )
        row = models_repo.get(db, PROVIDER_PLAN, "plan-alpha")
        assert row is not None and row.vision_probe == "unknown" and row.probed_at
        assert row.supports_vision is False  # the curated value is untouched


def test_a_newer_definite_result_replaces_an_older_one(
    session_factory: sessionmaker[Session], curated: object
) -> None:
    _seed(session_factory)
    with session_factory() as db:
        now = datetime.now(UTC)
        discovery.record_probe(db, ProbeOutcome(PROVIDER_PLAN, "plan-beta", "failed", now))
        discovery.record_probe(db, ProbeOutcome(PROVIDER_PLAN, "plan-beta", "passed", now))
        row = models_repo.get(db, PROVIDER_PLAN, "plan-beta")
        assert row is not None and row.vision_probe == "passed"
