"""Client-side pacing for OpenAlgo calls, and retry with backoff.

Why pace on our side (docs/phase0-research.md, section b2):
- OpenAlgo spaces broker history calls about 0.35 s apart process-wide and
  shares that gate with its own UI. Calling faster only earns "busy" (HTTP
  429) answers, so history calls are booked at least 0.4 s apart.
- Other data routes default to 10 per second on the server; we stay at 5.
- A 429 or "busy" answer is retried up to 3 times with exponential backoff.

The limiter books slots under a lock and sleeps outside it, so concurrent
callers are spaced evenly instead of waking together as a burst.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, TypeVar

from app.adapters.openalgo.errors import RATE_LIMITED, GatewayError

logger = logging.getLogger(__name__)

CallKind = Literal["history", "other"]
T = TypeVar("T")

Clock = Callable[[], float]
Sleeper = Callable[[float], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class RateLimits:
    history_spacing: float = 0.4  # seconds between history calls
    other_per_second: int = 5  # other calls in any one-second window
    max_retries: int = 3  # retries after the first attempt
    backoff_base: float = 0.5  # first retry delay; doubles each time
    backoff_max: float = 4.0


class RateLimiter:
    """Async pacing for the two call classes. Safe across event loops.

    A ``threading.Lock`` (not an asyncio lock) guards the booking because it
    is held only for a few float operations and must work even if callers
    run on different event loops, as happens under the test client.
    """

    def __init__(
        self,
        limits: RateLimits | None = None,
        *,
        clock: Clock = time.monotonic,
        sleep: Sleeper = asyncio.sleep,
    ) -> None:
        self.limits = limits or RateLimits()
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_history_slot = 0.0
        self._other_calls: deque[float] = deque()

    def _book(self, kind: CallKind) -> float:
        """Reserve a start time and return how long to wait for it."""
        with self._lock:
            now = self._clock()
            if kind == "history":
                slot = max(now, self._next_history_slot)
                self._next_history_slot = slot + self.limits.history_spacing
                return slot - now
            window = 1.0
            calls = self._other_calls
            while calls and calls[0] <= now - window:
                calls.popleft()
            if len(calls) < self.limits.other_per_second:
                slot = now
            else:
                # The slot frees up one window after the oldest call that
                # still counts; booking it keeps later callers in order.
                slot = calls[len(calls) - self.limits.other_per_second] + window
            calls.append(slot)
            return max(0.0, slot - now)

    async def acquire(self, kind: CallKind) -> None:
        wait = self._book(kind)
        if wait > 0:
            await self._sleep(wait)

    def backoff_delay(self, attempt: int) -> float:
        """Delay before retry number ``attempt`` (1-based)."""
        delay = self.limits.backoff_base * (2 ** (attempt - 1))
        return float(min(delay, self.limits.backoff_max))

    async def run(self, kind: CallKind, call: Callable[[], Awaitable[T]]) -> T:
        """Run ``call`` paced, retrying throttling GatewayErrors with backoff."""
        attempt = 0
        while True:
            await self.acquire(kind)
            try:
                return await call()
            except GatewayError as exc:
                if not exc.is_retryable:
                    raise
                if attempt >= self.limits.max_retries:
                    raise GatewayError(
                        RATE_LIMITED,
                        f"OpenAlgo is still busy after {attempt} retries: {exc.message}",
                        status_code=exc.status_code,
                    ) from exc
                attempt += 1
                delay = self.backoff_delay(attempt)
                logger.info(
                    "OpenAlgo %s call throttled (%s); retry %d of %d in %.1f s",
                    kind,
                    exc.error_type,
                    attempt,
                    self.limits.max_retries,
                    delay,
                )
                await self._sleep(delay)
