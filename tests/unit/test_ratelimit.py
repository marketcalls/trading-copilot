"""Pacing and retry timing, with a fake clock (no real sleeps)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from app.adapters.openalgo.errors import RATE_LIMITED, GatewayError
from app.adapters.openalgo.ratelimit import RateLimiter, RateLimits


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 6))
        self.now += seconds


def _limiter(fake: FakeTime, **limits: float) -> RateLimiter:
    return RateLimiter(RateLimits(**limits), clock=fake.clock, sleep=fake.sleep)  # type: ignore[arg-type]


def test_history_calls_are_spaced_at_least_0_4_seconds() -> None:
    fake = FakeTime()
    limiter = _limiter(fake)
    # Three callers booking at the same instant get evenly spaced slots.
    waits = [limiter._book("history") for _ in range(3)]
    assert waits == pytest.approx([0.0, 0.4, 0.8])


def test_history_spacing_after_idle_time_does_not_wait() -> None:
    fake = FakeTime()
    limiter = _limiter(fake)
    asyncio.run(limiter.acquire("history"))
    fake.now += 5
    asyncio.run(limiter.acquire("history"))
    assert fake.sleeps == []


def test_other_calls_at_most_five_per_second() -> None:
    fake = FakeTime()
    limiter = _limiter(fake)
    waits = [limiter._book("other") for _ in range(11)]
    assert waits[:5] == [0.0] * 5
    assert waits[5:10] == pytest.approx([1.0] * 5)
    assert waits[10] == pytest.approx(2.0)


def test_sequential_other_calls_respect_window() -> None:
    fake = FakeTime()
    limiter = _limiter(fake)

    async def run() -> None:
        for _ in range(7):
            await limiter.acquire("other")

    asyncio.run(run())
    assert sum(fake.sleeps) == pytest.approx(1.0)


def _flaky(errors: list[GatewayError]) -> tuple[Callable[[], Awaitable[str]], list[int]]:
    attempts = [0]

    async def call() -> str:
        attempts[0] += 1
        if errors:
            raise errors.pop(0)
        return "ok"

    return call, attempts


def test_retries_http_429_with_exponential_backoff() -> None:
    fake = FakeTime()
    limiter = _limiter(fake, history_spacing=0.0)
    call, attempts = _flaky(
        [
            GatewayError("http_error", "HTTP 429: Too Many Requests", status_code=429),
            GatewayError("http_error", "HTTP 429: Too Many Requests", status_code=429),
        ]
    )
    assert asyncio.run(limiter.run("history", call)) == "ok"
    assert attempts[0] == 3
    assert fake.sleeps == [0.5, 1.0]


def test_retries_busy_message() -> None:
    fake = FakeTime()
    limiter = _limiter(fake, history_spacing=0.0)
    call, attempts = _flaky([GatewayError("api_error", "Broker is busy, try again shortly")])
    assert asyncio.run(limiter.run("history", call)) == "ok"
    assert attempts[0] == 2


def test_gives_up_after_three_retries_as_rate_limited() -> None:
    fake = FakeTime()
    limiter = _limiter(fake, history_spacing=0.0)
    call, attempts = _flaky(
        [GatewayError("http_error", "HTTP 429", status_code=429) for _ in range(10)]
    )
    with pytest.raises(GatewayError) as info:
        asyncio.run(limiter.run("history", call))
    assert info.value.error_type == RATE_LIMITED
    assert attempts[0] == 4  # first try plus 3 retries
    assert fake.sleeps == [0.5, 1.0, 2.0]


@pytest.mark.parametrize(
    "error_type", ["connection_error", "timeout_error", "api_error", "no_data", "json_error"]
)
def test_non_throttling_errors_are_not_retried(error_type: str) -> None:
    fake = FakeTime()
    limiter = _limiter(fake)
    call, attempts = _flaky([GatewayError(error_type, "boom")])
    with pytest.raises(GatewayError):
        asyncio.run(limiter.run("history", call))
    assert attempts[0] == 1


def test_backoff_is_capped() -> None:
    limiter = RateLimiter(RateLimits(backoff_base=1.0, backoff_max=3.0))
    assert [limiter.backoff_delay(n) for n in (1, 2, 3, 4)] == [1.0, 2.0, 3.0, 3.0]
