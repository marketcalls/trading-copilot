"""Read-only gateway to OpenAlgo market data.

How "the agent never places orders" is enforced in code, in layers:

1. The SDK client is built from ``openalgo.data.DataAPI``, the data-only
   class. Unlike ``openalgo.api`` it has no order, GTT, funds, position or
   account methods at all, so even the raw client cannot place an order.
2. ``DataGateway`` keeps that client, the credential source and the client
   factory in name-mangled private slots and exposes only the allow-listed
   data methods (``ALLOWED_METHODS``). No method hands the client, or the
   credentials, to a caller-supplied callable.
3. Every SDK call goes through one private dispatcher that refuses any
   method name outside ``ALLOWED_METHODS``.

tests/unit/test_gateway_safety.py guards all three.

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
import math
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Final, Protocol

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

# The only SDK methods the gateway ever calls. ``symbol`` and ``search`` are
# instrument reference data (tick size, lot size, matching symbols) and
# ``quotes`` is a market data snapshot: all read-only like the other two.
# Phase 9 (the Research agent) adds ``multiquotes`` (the same snapshot for
# several instruments in one request) and ``expiry`` (the listed expiry
# dates of a futures or options underlying, reference data). Both are
# defined by the data-only DataAPI class, like the rest.
ALLOWED_METHODS: Final[frozenset[str]] = frozenset(
    {"intervals", "history", "symbol", "quotes", "search", "multiquotes", "expiry"}
)
# The gateway's public data methods. They map onto ALLOWED_METHODS
# (symbol_info calls the SDK's symbol, multi_quotes its multiquotes and
# expiry_dates its expiry); the safety test pins both lists.
PUBLIC_DATA_METHODS: Final[frozenset[str]] = frozenset(
    {"intervals", "history", "symbol_info", "quotes", "search", "multi_quotes", "expiry_dates"}
)
# Instruments per multiquotes request: the Research agent compares at most
# ten, and a bound keeps one request small.
MAX_MULTI_QUOTES: Final = 20
EXPIRY_INSTRUMENT_TYPES: Final[frozenset[str]] = frozenset({"futures", "options"})
# Exchanges OpenAlgo lists expiries for (its F_AND_O_EXCHANGES).
EXPIRY_EXCHANGES: Final[frozenset[str]] = frozenset({"NFO", "BFO", "MCX", "CDS", "BCD", "NCDEX"})
MAX_EXPIRIES: Final = 60
# A broad query ("NIFTY") matches thousands of contracts; nobody reads past
# the first page, and a short list keeps the agent's context small.
MAX_SEARCH_RESULTS: Final = 50
_QUERY_TEXT: Final = re.compile(r"^[A-Za-z0-9&._ -]{1,64}$")

DEFAULT_TIMEOUT = 60.0
# Writing last_used_at on every call would turn each read into a DB write.
_MARK_USED_EVERY = 60.0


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
        *,
        upgrade_legacy: bool = True,
    ) -> None:
        self._session_factory = session_factory
        self._secrets = secrets_service
        self._settings = settings_service
        # False for read-only callers: do not re-seal a pre-binding v1 key.
        self._upgrade_legacy = upgrade_legacy

    def load(self) -> Credentials:
        with self._session_factory() as db:
            host = self._settings.openalgo_host(db)
            try:
                # The key is bound to the host it was entered for, so a host
                # changed behind the UI's back makes it unreadable instead of
                # sending it to the new host.
                key = self._secrets.get(
                    db, OPENALGO_API_KEY, context=host, upgrade=self._upgrade_legacy
                )
            except SecretUnavailableError as exc:
                raise GatewayError(
                    KEY_UNAVAILABLE,
                    "The saved OpenAlgo API key cannot be decrypted: it was saved for a "
                    "different OpenAlgo host, or the app keys changed. "
                    "Enter the key again under Settings.",
                ) from exc
            if not key:
                raise GatewayError(
                    NOT_CONFIGURED, "No OpenAlgo API key is saved. Add it under Settings first."
                )
            return Credentials(host=host, api_key=key)

    def mark_used(self) -> None:
        with self._session_factory() as db:
            self._secrets.touch_last_used(db, OPENALGO_API_KEY)


ClientFactory = Callable[..., Any]


def _default_factory(*, api_key: str, host: str, timeout: float) -> Any:
    # DataAPI, not openalgo.api: the data-only class has intervals and
    # history but no order, funds or position methods to reach by accident.
    # Imported here so importing the gateway (for example in tests that
    # inject a fake factory) does not pull in the whole SDK.
    from openalgo.data import DataAPI

    return DataAPI(api_key=api_key, host=host, timeout=timeout)


class DataGateway:
    """The only object that talks to OpenAlgo. Exposes the read-only data methods only."""

    # Slots keep instances free of a __dict__, so nothing can attach a public
    # alias to the client later; double underscores mangle the private names
    # so they are not reachable as ordinary attributes either.
    __slots__ = (
        "__client",
        "__closed",
        "__factory",
        "__inflight",
        "__last_marked",
        "__limiter",
        "__lock",
        "__retired",
        "__source",
        "__timeout",
    )

    def __init__(
        self,
        source: CredentialSource,
        *,
        limiter: RateLimiter | None = None,
        client_factory: ClientFactory | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.__source = source
        self.__limiter = limiter or RateLimiter()
        self.__factory = client_factory or _default_factory
        self.__timeout = timeout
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
        result = await self.__limiter.run("other", self.__call_intervals)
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
        params = {
            "symbol": symbol,
            "exchange": exchange,
            "interval": interval,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
        }
        result = await self.__limiter.run("history", lambda: self.__call_history(params))
        return _parse_history(result)

    async def symbol_info(self, *, symbol: str, exchange: str) -> dict[str, Any]:
        """Reference data for one instrument: tick size, lot size, name, type.

        Returns ``{symbol, exchange, tick_size, lot_size, name,
        instrument_type}``; numbers the broker left out or sent malformed
        are None, never guessed. Raises GatewayError (for example when
        OpenAlgo does not know the symbol).
        """
        try:
            symbol = exchanges.normalise_symbol(symbol)
            exchange = exchanges.normalise_exchange(exchange)
        except ValueError as exc:
            raise GatewayError(INVALID_REQUEST, str(exc)) from exc
        params = {"symbol": symbol, "exchange": exchange}
        result = await self.__limiter.run("other", lambda: self.__call_symbol(params))
        return _parse_symbol(result, symbol, exchange)

    async def quotes(self, *, symbol: str, exchange: str) -> dict[str, Any]:
        """Latest quote snapshot for one instrument.

        Returns ``{symbol, exchange, ltp, open, high, low, prev_close, bid,
        ask, volume, oi}``; a field the broker left out or sent malformed is
        None, never guessed. Raises GatewayError.
        """
        try:
            symbol = exchanges.normalise_symbol(symbol)
            exchange = exchanges.normalise_exchange(exchange)
        except ValueError as exc:
            raise GatewayError(INVALID_REQUEST, str(exc)) from exc
        params = {"symbol": symbol, "exchange": exchange}
        result = await self.__limiter.run("other", lambda: self.__call_quotes(params))
        return _parse_quote(result, symbol, exchange)

    async def search(self, *, query: str, exchange: str | None = None) -> list[dict[str, Any]]:
        """Instruments matching ``query`` (optionally on one exchange), at most 50.

        Each item is ``{symbol, exchange, name, instrument_type, lot_size,
        tick_size, expiry, strike}``. Broker tokens and broker symbols stay
        behind. An empty list means no match. Raises GatewayError.
        """
        text = " ".join(str(query or "").split())
        if not _QUERY_TEXT.match(text):
            raise GatewayError(
                INVALID_REQUEST,
                "query must be 1 to 64 letters, digits, spaces or & . _ -",
            )
        params: dict[str, str] = {"query": text}
        if exchange:
            try:
                params["exchange"] = exchanges.normalise_exchange(exchange)
            except ValueError as exc:
                raise GatewayError(INVALID_REQUEST, str(exc)) from exc
        result = await self.__limiter.run("other", lambda: self.__call_search(params))
        return _parse_search(result)

    async def multi_quotes(self, *, items: Sequence[tuple[str, str]]) -> list[dict[str, Any]]:
        """Latest quotes of several instruments in one request.

        ``items`` is ``[(symbol, exchange), ...]`` (1 to 20). Returns one
        entry per instrument in the answer: the quote fields of
        :meth:`quotes`, or ``{symbol, exchange, error}`` for an instrument
        OpenAlgo could not quote. Raises GatewayError for a bad request or
        a failed call.
        """
        pairs: list[dict[str, str]] = []
        for symbol, exchange in items:
            try:
                pairs.append(
                    {
                        "symbol": exchanges.normalise_symbol(symbol),
                        "exchange": exchanges.normalise_exchange(exchange),
                    }
                )
            except ValueError as exc:
                raise GatewayError(INVALID_REQUEST, str(exc)) from exc
        if not pairs or len(pairs) > MAX_MULTI_QUOTES:
            raise GatewayError(
                INVALID_REQUEST, f"multi_quotes takes 1 to {MAX_MULTI_QUOTES} instruments"
            )
        result = await self.__limiter.run("other", lambda: self.__call_multiquotes(pairs))
        return _parse_multiquotes(result)

    async def expiry_dates(
        self, *, symbol: str, exchange: str, instrument_type: str
    ) -> list[str]:
        """Listed expiry dates of a futures or options underlying, soonest first.

        ``exchange`` is an F&O exchange (NFO, BFO, MCX, CDS, BCD, NCDEX) and
        ``instrument_type`` is ``futures`` or ``options``. Raises GatewayError.
        """
        kind = str(instrument_type or "").strip().lower()
        if kind not in EXPIRY_INSTRUMENT_TYPES:
            raise GatewayError(INVALID_REQUEST, "instrument_type must be futures or options")
        try:
            symbol = exchanges.normalise_symbol(symbol)
            exchange = exchanges.normalise_exchange(exchange)
        except ValueError as exc:
            raise GatewayError(INVALID_REQUEST, str(exc)) from exc
        if exchange not in EXPIRY_EXCHANGES:
            raise GatewayError(
                INVALID_REQUEST, "expiry dates are listed for NFO, BFO, MCX, CDS, BCD or NCDEX"
            )
        params = {"symbol": symbol, "exchange": exchange, "instrumenttype": kind}
        result = await self.__limiter.run("other", lambda: self.__call_expiry(params))
        return _parse_expiry(result)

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

    # Internals. Each SDK method has its own private caller; none of them
    # accepts a callable, so the raw client never leaves this class.

    async def __call_intervals(self) -> Any:
        return await self.__invoke("intervals", {})

    async def __call_history(self, params: Mapping[str, str]) -> Any:
        return await self.__invoke("history", dict(params))

    async def __call_symbol(self, params: Mapping[str, str]) -> Any:
        return await self.__invoke("symbol", dict(params))

    async def __call_quotes(self, params: Mapping[str, str]) -> Any:
        return await self.__invoke("quotes", dict(params))

    async def __call_search(self, params: Mapping[str, str]) -> Any:
        return await self.__invoke("search", dict(params))

    async def __call_multiquotes(self, pairs: Sequence[Mapping[str, str]]) -> Any:
        return await self.__invoke("multiquotes", {"symbols": [dict(p) for p in pairs]})

    async def __call_expiry(self, params: Mapping[str, str]) -> Any:
        return await self.__invoke("expiry", dict(params))

    async def __invoke(self, method: str, kwargs: dict[str, Any]) -> Any:
        """Call one allow-listed SDK method in a worker thread."""
        if method not in ALLOWED_METHODS:
            # Unreachable through the public API; a hard stop if a future
            # edit ever routes another name through here.
            raise GatewayError(INVALID_REQUEST, f"{method} is not an allowed OpenAlgo method")
        client = await anyio.to_thread.run_sync(self.__lease)
        try:
            bound = getattr(client, method)
            result = await anyio.to_thread.run_sync(lambda: bound(**kwargs))
        finally:
            self.__release(client)
        if _is_success(result):
            await anyio.to_thread.run_sync(self.__mark_used)
        else:
            _check_sdk_error(result)
        return result

    def __lease(self) -> Any:
        with self.__lock:
            if self.__closed:
                raise GatewayError(NOT_CONFIGURED, "The OpenAlgo gateway is shut down.")
            client = self.__client
        if client is None:
            # Load outside the lock: it reads and decrypts from the database.
            creds = self.__source.load()
            new_client = self.__factory(
                api_key=creds.api_key, host=creds.host, timeout=self.__timeout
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

    def __release(self, client: Any) -> None:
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

    def __mark_used(self) -> None:
        now = time.monotonic()
        with self.__lock:
            if self.__last_marked and now - self.__last_marked < _MARK_USED_EVERY:
                return
            self.__last_marked = now
        try:
            self.__source.mark_used()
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


def _positive_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _positive_int(value: Any) -> int | None:
    number = _positive_float(value)
    return int(number) if number is not None and number == int(number) else None


def _short_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:limit]


def _parse_symbol(result: Any, symbol: str, exchange: str) -> dict[str, Any]:
    data = result.get("data") if isinstance(result, Mapping) else None
    if not isinstance(data, Mapping):
        raise GatewayError(INVALID_RESPONSE, "symbol() answer has no data object")
    # Only the reference fields the app uses are copied; broker tokens and
    # anything else in the answer stay behind.
    return {
        "symbol": symbol,
        "exchange": exchange,
        "tick_size": _positive_float(data.get("tick_size")),
        "lot_size": _positive_int(data.get("lotsize", data.get("lot_size"))),
        "name": _short_text(data.get("name"), 128),
        "instrument_type": _short_text(data.get("instrumenttype"), 32),
    }


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _non_negative(value: Any) -> float | None:
    number = _finite_float(value)
    return number if number is not None and number >= 0 else None


_QUOTE_FIELDS: Final[tuple[str, ...]] = (
    "ltp",
    "open",
    "high",
    "low",
    "prev_close",
    "bid",
    "ask",
    "volume",
    "oi",
)


def _parse_quote(result: Any, symbol: str, exchange: str) -> dict[str, Any]:
    data = result.get("data") if isinstance(result, Mapping) else None
    if not isinstance(data, Mapping):
        raise GatewayError(INVALID_RESPONSE, "quotes() answer has no data object")
    quote: dict[str, Any] = {"symbol": symbol, "exchange": exchange}
    for name in _QUOTE_FIELDS:
        # Prices and volumes are never negative; a negative value is a broker
        # placeholder, so it becomes None like any other malformed field.
        quote[name] = _non_negative(data.get(name))
    return quote


def _parse_multiquotes(result: Any) -> list[dict[str, Any]]:
    rows = result.get("results") if isinstance(result, Mapping) else None
    if not isinstance(rows, list | tuple):
        raise GatewayError(INVALID_RESPONSE, "multiquotes() answer has no results list")
    out: list[dict[str, Any]] = []
    for row in rows[:MAX_MULTI_QUOTES]:
        if not isinstance(row, Mapping):
            continue
        symbol = _short_text(row.get("symbol"), 64)
        exchange = _short_text(row.get("exchange"), 16)
        if symbol is None or exchange is None:
            continue
        symbol, exchange = symbol.upper(), exchange.upper()
        data = row.get("data")
        if not isinstance(data, Mapping):
            # The broker's own words can carry anything; keep a short line only.
            error = _short_text(row.get("error"), 160) or "no quote returned"
            out.append({"symbol": symbol, "exchange": exchange, "error": error})
            continue
        out.append(_parse_quote({"data": data}, symbol, exchange))
    return out


def _parse_expiry(result: Any) -> list[str]:
    data = result.get("data") if isinstance(result, Mapping) else None
    if data is None:
        return []
    if not isinstance(data, list | tuple):
        raise GatewayError(INVALID_RESPONSE, "expiry() answer data is not a list")
    dates = [text for text in (_short_text(v, 32) for v in data) if text]
    return dates[:MAX_EXPIRIES]


def _parse_search(result: Any) -> list[dict[str, Any]]:
    data = result.get("data") if isinstance(result, Mapping) else None
    if data is None:
        return []
    if not isinstance(data, list | tuple):
        raise GatewayError(INVALID_RESPONSE, "search() answer data is not a list")
    items: list[dict[str, Any]] = []
    for row in data:
        if not isinstance(row, Mapping):
            continue
        symbol = _short_text(row.get("symbol"), 64)
        exchange = _short_text(row.get("exchange"), 16)
        if symbol is None or exchange is None:
            continue
        # Reference fields only: broker tokens and broker symbols stay behind.
        items.append(
            {
                "symbol": symbol.upper(),
                "exchange": exchange.upper(),
                "name": _short_text(row.get("name"), 128),
                "instrument_type": _short_text(row.get("instrumenttype"), 32),
                "lot_size": _positive_int(row.get("lotsize", row.get("lot_size"))),
                "tick_size": _positive_float(row.get("tick_size")),
                "expiry": _short_text(row.get("expiry"), 32),
                "strike": _positive_float(row.get("strike")),
            }
        )
        if len(items) >= MAX_SEARCH_RESULTS:
            break
    return items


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
