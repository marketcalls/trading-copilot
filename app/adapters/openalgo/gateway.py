"""Read-only gateway to OpenAlgo market data.

``openalgo.api`` mixes data methods with order, GTT, account and options
methods on one object. Nothing outside this module ever gets that object:
``DataGateway`` keeps it in a name-mangled private slot and exposes only the
allow-listed data methods (``ALLOWED_METHODS``). That is how "the agent never
places orders" is enforced in code: there is simply no path from the gateway
to an order method. tests/unit/test_gateway_safety.py guards this.

Other properties:
- SDK calls are blocking (httpx), so they run in a worker thread.
- Every SDK answer becomes data or a ``GatewayError`` (the SDK returns error
  dicts instead of raising, and ``history`` may return one instead of a frame).
- Calls are paced and throttling answers retried (see ratelimit.py).
- The client is built lazily from the saved key and host, rebuilt after
  either changes (``invalidate``), and closed on shutdown.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Final, Protocol, TypeVar

import anyio.to_thread
import pandas as pd
from sqlalchemy.orm import Session, sessionmaker

from app.adapters.openalgo import exchanges
from app.adapters.openalgo.errors import (
    INVALID_REQUEST,
    INVALID_RESPONSE,
    KEY_UNAVAILABLE,
    NO_DATA,
    NOT_CONFIGURED,
    GatewayError,
    from_sdk_error,
)
from app.adapters.openalgo.normalise import NormaliseError, frame_to_rows
from app.adapters.openalgo.ratelimit import RateLimiter
from app.db.repositories.ohlcv import BarRow
from app.services.secrets_service import OPENALGO_API_KEY, SecretsService, SecretUnavailableError
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

# The only SDK methods the gateway ever calls. Phase 2 may add quotes,
# multiquotes, depth, symbol, search, expiry, instruments, holidays, timings.
ALLOWED_METHODS: Final[frozenset[str]] = frozenset({"intervals", "history"})

DEFAULT_TIMEOUT = 60.0
# Writing last_used_at on every call would turn each read into a DB write.
_MARK_USED_EVERY = 60.0

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class Credentials:
    host: str
    # repr=False keeps the key out of tracebacks and debug output.
    api_key: str = field(repr=False)


class CredentialSource(Protocol):
    def load(self) -> Credentials:
        """Current key and host. Raises GatewayError if no usable key."""
        ...

    def mark_used(self) -> None:
        """Called after a successful OpenAlgo call."""
        ...


class DbCredentialSource:
    """Reads the sealed API key and the host setting from the database."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        secrets_service: SecretsService,
        settings_service: SettingsService,
    ) -> None:
        self._session_factory = session_factory
        self._secrets = secrets_service
        self._settings = settings_service

    def load(self) -> Credentials:
        with self._session_factory() as db:
            try:
                key = self._secrets.get(db, OPENALGO_API_KEY)
            except SecretUnavailableError as exc:
                raise GatewayError(
                    KEY_UNAVAILABLE,
                    "The saved OpenAlgo API key cannot be decrypted (the app keys changed). "
                    "Enter the key again under Settings.",
                ) from exc
            if not key:
                raise GatewayError(
                    NOT_CONFIGURED, "No OpenAlgo API key is saved. Add it under Settings first."
                )
            return Credentials(host=self._settings.openalgo_host(db), api_key=key)

    def mark_used(self) -> None:
        with self._session_factory() as db:
            self._secrets.touch_last_used(db, OPENALGO_API_KEY)


ClientFactory = Callable[..., Any]


def _default_factory(*, api_key: str, host: str, timeout: float) -> Any:
    # Imported here so importing the gateway (for example in tests that
    # inject a fake factory) does not pull in the whole SDK.
    from openalgo import api

    return api(api_key=api_key, host=host, timeout=timeout)


class DataGateway:
    """The only object that talks to OpenAlgo. Exposes intervals and history."""

    # Slots keep instances free of a __dict__, so nothing can attach a public
    # alias to the client later; double underscores mangle the private names.
    __slots__ = (
        "__client",
        "__closed",
        "__inflight",
        "__last_marked",
        "__lock",
        "__retired",
        "_factory",
        "_limiter",
        "_source",
        "_timeout",
    )

    def __init__(
        self,
        source: CredentialSource,
        *,
        limiter: RateLimiter | None = None,
        client_factory: ClientFactory | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self._source = source
        self._limiter = limiter or RateLimiter()
        self._factory = client_factory or _default_factory
        self._timeout = timeout
        self.__client: Any = None
        self.__closed = False
        self.__lock = threading.Lock()
        # In-flight call counts per client, so a client replaced mid-call is
        # closed only after that call returns.
        self.__inflight: dict[int, int] = {}
        self.__retired: dict[int, Any] = {}
        self.__last_marked = 0.0

    # Public, allow-listed data methods.

    async def intervals(self) -> dict[str, list[str]]:
        """Broker intervals grouped as seconds, minutes, hours, days, weeks, months."""
        result = await self._limiter.run("other", lambda: self._call(lambda c: c.intervals()))
        return _parse_intervals(result)

    async def history(
        self,
        *,
        symbol: str,
        exchange: str,
        interval: str,
        start_date: date,
        end_date: date,
    ) -> list[BarRow]:
        """Bars for [start_date, end_date] (IST dates, inclusive) as epoch-second rows.

        Raises GatewayError; ``error_type == "no_data"`` means the broker has
        no bars in that range (a weekend, a holiday or before listing).
        """
        try:
            symbol = exchanges.normalise_symbol(symbol)
            exchange = exchanges.normalise_exchange(exchange)
            interval = exchanges.normalise_interval(interval)
        except ValueError as exc:
            raise GatewayError(INVALID_REQUEST, str(exc)) from exc
        if start_date > end_date:
            raise GatewayError(INVALID_REQUEST, "start_date is after end_date")

        def call(client: Any) -> Any:
            return client.history(
                symbol=symbol,
                exchange=exchange,
                interval=interval,
                start_date=start_date.isoformat(),
                end_date=end_date.isoformat(),
            )

        result = await self._limiter.run("history", lambda: self._call(call))
        return _parse_history(result)

    # Lifecycle.

    def invalidate(self) -> None:
        """Drop the client so the next call rebuilds it from the saved key and host."""
        with self.__lock:
            old = self.__client
            self.__client = None
            if old is not None and self.__inflight.get(id(old), 0) > 0:
                self.__retired[id(old)] = old
                old = None
        if old is not None:
            _close_quietly(old)

    def close(self) -> None:
        """Close the client and refuse further calls (app shutdown)."""
        with self.__lock:
            self.__closed = True
        self.invalidate()

    async def aclose(self) -> None:
        await anyio.to_thread.run_sync(self.close)

    # Internals.

    async def _call(self, fn: Callable[[Any], T]) -> T:
        client = await anyio.to_thread.run_sync(self._lease)
        try:
            result = await anyio.to_thread.run_sync(fn, client)
        finally:
            self._release(client)
        if _is_success(result):
            await anyio.to_thread.run_sync(self._mark_used)
        else:
            _check_sdk_error(result)
        return result

    def _lease(self) -> Any:
        with self.__lock:
            if self.__closed:
                raise GatewayError(NOT_CONFIGURED, "The OpenAlgo gateway is shut down.")
            client = self.__client
        if client is None:
            # Load outside the lock: it reads and decrypts from the database.
            creds = self._source.load()
            new_client = self._factory(
                api_key=creds.api_key, host=creds.host, timeout=self._timeout
            )
            with self.__lock:
                if self.__client is None:
                    self.__client = new_client
                    logger.info("OpenAlgo client created for %s", creds.host)
                else:  # another thread won the race; keep its client
                    _close_quietly(new_client)
                client = self.__client
        with self.__lock:
            self.__inflight[id(client)] = self.__inflight.get(id(client), 0) + 1
        return client

    def _release(self, client: Any) -> None:
        to_close = None
        with self.__lock:
            count = self.__inflight.get(id(client), 1) - 1
            if count > 0:
                self.__inflight[id(client)] = count
            else:
                self.__inflight.pop(id(client), None)
                to_close = self.__retired.pop(id(client), None)
        if to_close is not None:
            _close_quietly(to_close)

    def _mark_used(self) -> None:
        now = time.monotonic()
        with self.__lock:
            if self.__last_marked and now - self.__last_marked < _MARK_USED_EVERY:
                return
            self.__last_marked = now
        try:
            self._source.mark_used()
        except Exception:  # bookkeeping must not fail a data call
            logger.exception("Could not record OpenAlgo key use")


def _close_quietly(client: Any) -> None:
    try:
        client.close()
    except Exception:
        logger.exception("Closing the OpenAlgo client failed")


def _is_success(result: Any) -> bool:
    if isinstance(result, pd.DataFrame):
        return True
    return isinstance(result, Mapping) and result.get("status") == "success"


def _check_sdk_error(result: Any) -> None:
    """Raise the GatewayError an SDK answer stands for (inside the retry loop)."""
    if isinstance(result, Mapping):
        if result.get("status") == "error" or "error_type" in result:
            raise from_sdk_error(result)
        raise GatewayError(INVALID_RESPONSE, "OpenAlgo answered without a success status")
    raise GatewayError(INVALID_RESPONSE, f"OpenAlgo returned an unexpected {type(result).__name__}")


def _parse_intervals(result: Any) -> dict[str, list[str]]:
    data = result.get("data") if isinstance(result, Mapping) else None
    if not isinstance(data, Mapping):
        raise GatewayError(INVALID_RESPONSE, "intervals() answer has no data object")
    groups: dict[str, list[str]] = {}
    for group in exchanges.INTERVAL_GROUPS:
        values = data.get(group) or []
        if not isinstance(values, list | tuple):
            raise GatewayError(INVALID_RESPONSE, f"intervals() group {group} is not a list")
        groups[group] = [str(v).strip() for v in values if isinstance(v, str) and v.strip()]
    return groups


def _parse_history(result: Any) -> list[BarRow]:
    if not isinstance(result, pd.DataFrame):
        raise GatewayError(INVALID_RESPONSE, "history() did not return a DataFrame")
    try:
        rows = frame_to_rows(result)
    except NormaliseError as exc:
        raise GatewayError("processing_error", str(exc)) from exc
    if not rows:
        raise GatewayError(NO_DATA, "No data available for the specified period")
    return rows
