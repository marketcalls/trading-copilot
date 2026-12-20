"""One background event loop that owns every change to the sign-in record.

Refreshes, the sign-in commit and sign-out all run as coroutines on this
loop, under one :class:`asyncio.Lock`, so a rotating refresh token is never
presented twice by this process. Callers on any thread or event loop submit
work and wait for it; cancelling a waiter never cancels the work, because a
refresh token already sent must have its successor saved.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
from collections.abc import Coroutine
from typing import Any, TypeVar

from app.services.llm.oauth import errors

logger = logging.getLogger(__name__)

T = TypeVar("T")

_STOP_JOIN_SECONDS = 5.0


class Custody:
    """A daemon thread running an event loop, started on first use."""

    def __init__(self, name: str = "chatgpt-custody") -> None:
        self._name = name
        self._guard = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._mutex: asyncio.Lock | None = None

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._guard:
            if self._loop is not None and self._thread is not None and self._thread.is_alive():
                return self._loop
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def run() -> None:
                asyncio.set_event_loop(loop)
                loop.call_soon(ready.set)
                try:
                    loop.run_forever()
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                finally:
                    loop.close()

            thread = threading.Thread(target=run, name=self._name, daemon=True)
            thread.start()
            ready.wait(_STOP_JOIN_SECONDS)
            self._loop, self._thread, self._mutex = loop, thread, None
            return loop

    def mutex(self) -> asyncio.Lock:
        """The lock every record change holds. Use only from coroutines on this loop."""
        if self._mutex is None:
            self._mutex = asyncio.Lock()
        return self._mutex

    def in_custody(self) -> bool:
        return self._thread is not None and threading.current_thread() is self._thread

    def submit(self, coro: Coroutine[Any, Any, T]) -> concurrent.futures.Future[T]:
        """Schedule ``coro`` on the custody loop and return its future."""
        loop = self._ensure_loop()
        return asyncio.run_coroutine_threadsafe(coro, loop)

    def wait_sync(self, future: concurrent.futures.Future[T], timeout: float) -> T:
        """Block this (non-custody) thread until ``future`` is done.

        Raises:
            OAuthError: SLOW on timeout (the work keeps running), or the work's own error.
        """
        if self.in_custody():
            raise RuntimeError("custody work must not wait for itself")
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            raise errors.OAuthError(errors.SLOW) from None

    async def wait(self, future: concurrent.futures.Future[T], seconds: float) -> T:
        """Await ``future`` from any event loop without being able to cancel it.

        Raises:
            OAuthError: SLOW on timeout (the work keeps running), or the work's own error.
        """
        try:
            return await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(future)), seconds)
        except TimeoutError:
            raise errors.OAuthError(errors.SLOW) from None

    def run_sync(self, coro: Coroutine[Any, Any, T], timeout: float) -> T:
        return self.wait_sync(self.submit(coro), timeout)

    def stop(self) -> None:
        """Stop the loop (pending work is abandoned) and join the thread."""
        with self._guard:
            loop, thread = self._loop, self._thread
            self._loop = self._thread = self._mutex = None
        if loop is None or thread is None:
            return
        loop.call_soon_threadsafe(loop.stop)
        if thread is not threading.current_thread():
            thread.join(_STOP_JOIN_SECONDS)
