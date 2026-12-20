"""Run the async credential lookups from synchronous model calls.

Sign in with ChatGPT exposes ``async get_access_token()``; its single-flight
refresh lock lives on the app's event loop. Agno's synchronous ``Agent.run``
uses the OpenAI SDK's sync client from a worker thread, so the sync transport
needs the token from there without creating a second loop that would not own
that lock. When the app loop is known (registered at startup) the coroutine
runs on it; outside the app (scripts, unit tests) a private loop is fine.

Calling the sync path from the event loop thread itself would deadlock, so it
is refused with a clear error: async code must use ``Agent.arun``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

DEFAULT_TIMEOUT_SECONDS = 60.0

_main_loop: asyncio.AbstractEventLoop | None = None


class SyncOnLoopError(RuntimeError):
    """A synchronous model call was made on the event loop thread.

    The transports re-raise it instead of treating it as "no credential", so
    a programming mistake can never quietly move a run to the paid API key.
    """


def set_main_loop(loop: asyncio.AbstractEventLoop | None) -> None:
    """Register (or clear, with None) the app's event loop."""
    global _main_loop
    _main_loop = loop


def run_sync[T](
    factory: Callable[[], Awaitable[T]], *, timeout: float = DEFAULT_TIMEOUT_SECONDS
) -> T:
    """Run ``factory()`` to completion from synchronous code."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise SyncOnLoopError(
            "A synchronous model call was made on the event loop thread; use the async API."
        )
    loop = _main_loop
    if loop is not None and loop.is_running() and not loop.is_closed():
        future = asyncio.run_coroutine_threadsafe(_as_coroutine(factory), loop)
        return future.result(timeout)
    return asyncio.run(_as_coroutine(factory))


async def _as_coroutine[T](factory: Callable[[], Awaitable[T]]) -> T:
    return await factory()
