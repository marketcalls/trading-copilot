"""A non-blocking lock shared by every process that uses the same data dir.

The sign-in record is changed by a read, a network call and a write (a refresh
spends the rotating refresh token in between). Inside one process the custody
mutex serialises that; across processes (two app instances on one data dir)
an OS file lock next to the database does, so two processes never present
the same refresh token and a loser never overwrites the winner's tokens.

``try_acquire`` never blocks, so the custody event loop can poll it with
``asyncio.sleep`` in between instead of freezing.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)


class StoreLock(Protocol):
    """What :class:`app.services.llm.oauth.store.Vault` needs from a lock."""

    def try_acquire(self) -> bool: ...

    def release(self) -> None: ...


class FileLock:
    """An exclusive lock on one byte of a lock file (``fcntl`` or ``msvcrt``)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def try_acquire(self) -> bool:
        if self._fd is not None:
            return False
        try:
            fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            logger.error(
                "The ChatGPT sign-in lock file could not be opened: %s", type(exc).__name__
            )
            raise
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            # Closing the descriptor releases the lock anyway.
            logger.debug("Unlocking the ChatGPT sign-in lock file failed; closing it")
        finally:
            os.close(fd)


class ThreadLock:
    """A process-local stand-in, for stores without a file (tests, in-memory DBs)."""

    def __init__(self, lock: threading.Lock) -> None:
        self._lock = lock
        self._held = False

    def try_acquire(self) -> bool:
        if self._held:
            return False
        self._held = self._lock.acquire(blocking=False)
        return self._held

    def release(self) -> None:
        if self._held:
            self._held = False
            self._lock.release()
