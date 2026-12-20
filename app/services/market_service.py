"""Quotes and symbol search for the agent, with a short in-memory cache.

Both calls go through the read-only DataGateway (``quotes`` and ``search``
are on its allow-list). The cache exists because one agent turn often asks
for the same quote or search several times (to state a fact, then to build a
table from it): without it each ask would spend an OpenAlgo call against the
shared rate limit. Lifetimes are short on purpose:

- quotes live for a few seconds, so a fact the agent states is never older
  than what the user would see by refreshing;
- searches live for minutes, because the instrument master changes once a
  day at most.

Errors are never cached: a transient failure must not stick. Results are
JSON-safe dicts with ``fetched_at`` as UTC epoch seconds plus an IST label,
so the agent and the chat UI can say how fresh a number is.
"""

from __future__ import annotations

import asyncio
import copy
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Protocol

from app.services.analysis.models import ist_label

# Seconds a cached answer stays valid.
QUOTE_TTL: Final = 5.0
SEARCH_TTL: Final = 300.0
# Entries kept per cache; the oldest is dropped first. Bounded so a long
# session that looks at many symbols cannot grow memory without limit.
MAX_ENTRIES: Final = 256

Clock = Callable[[], float]
WallClock = Callable[[], datetime]


class MarketGateway(Protocol):
    """The gateway methods this service needs (DataGateway satisfies it).

    ``multi_quotes``, ``symbol_info`` and ``expiry_dates`` serve the Research
    agent (Phase 9); a gateway without them only loses those tools.
    """

    async def quotes(self, *, symbol: str, exchange: str) -> dict[str, Any]: ...

    async def search(self, *, query: str, exchange: str | None = None) -> list[dict[str, Any]]: ...


@dataclass(slots=True)
class _Entry:
    expires: float
    value: Any


class _TtlCache:
    """A tiny LRU with per-entry expiry. Not shared across processes."""

    def __init__(self, ttl: float, clock: Clock, max_entries: int = MAX_ENTRIES) -> None:
        self._ttl = ttl
        self._clock = clock
        self._max = max_entries
        self._items: OrderedDict[tuple[str, ...], _Entry] = OrderedDict()

    def get(self, key: tuple[str, ...]) -> Any | None:
        entry = self._items.get(key)
        if entry is None:
            return None
        if entry.expires <= self._clock():
            del self._items[key]
            return None
        self._items.move_to_end(key)
        # A copy, so a caller that edits the answer cannot change the cache.
        return copy.deepcopy(entry.value)

    def put(self, key: tuple[str, ...], value: Any) -> None:
        self._items[key] = _Entry(self._clock() + self._ttl, copy.deepcopy(value))
        self._items.move_to_end(key)
        while len(self._items) > self._max:
            self._items.popitem(last=False)

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)


class MarketService:
    """Cached quotes and symbol search. One instance per app."""

    def __init__(
        self,
        gateway: MarketGateway,
        *,
        clock: Clock = time.monotonic,
        wall_clock: WallClock | None = None,
        quote_ttl: float = QUOTE_TTL,
        search_ttl: float = SEARCH_TTL,
    ) -> None:
        self._gateway = gateway
        self._wall = wall_clock or (lambda: datetime.now(UTC))
        self._quotes = _TtlCache(quote_ttl, clock)
        self._searches = _TtlCache(search_ttl, clock)
        # One lock per key, so concurrent asks for the same quote make one
        # OpenAlgo call and the rest read the cache it fills.
        self._locks: dict[tuple[str, ...], asyncio.Lock] = {}

    async def get_quote(self, symbol: str, exchange: str) -> dict[str, Any]:
        """Latest quote for one instrument (cached for a few seconds).

        Raises GatewayError (bad symbol or exchange, not configured, broker
        error).
        """
        key = ("quote", symbol.strip().upper(), exchange.strip().upper())
        cached = self._quotes.get(key)
        if cached is not None:
            return {**cached, "cached": True}
        async with self._lock(key):
            cached = self._quotes.get(key)
            if cached is not None:
                return {**cached, "cached": True}
            quote = await self._gateway.quotes(symbol=key[1], exchange=key[2])
            result = {**quote, **self._stamp()}
            self._quotes.put(key, result)
        return {**result, "cached": False}

    async def search_symbol(self, query: str, exchange: str | None = None) -> dict[str, Any]:
        """Instruments matching ``query``: ``{query, exchange, results[], count, ...}``.

        Raises GatewayError for an invalid query or a broker error.
        """
        text = " ".join(str(query or "").split())
        market = (exchange or "").strip().upper() or None
        key = ("search", text.upper(), market or "")
        cached = self._searches.get(key)
        if cached is not None:
            return {**cached, "cached": True}
        async with self._lock(key):
            cached = self._searches.get(key)
            if cached is not None:
                return {**cached, "cached": True}
            results = await self._gateway.search(query=text, exchange=market)
            payload = {
                "query": text,
                "exchange": market,
                "results": results,
                "count": len(results),
                **self._stamp(),
            }
            self._searches.put(key, payload)
        return {**payload, "cached": False}

    async def get_quotes(self, items: list[tuple[str, str]]) -> list[dict[str, Any]]:
        """Latest quotes of several instruments: cached ones as is, the rest in one request.

        Returns one entry per requested instrument, in order: the quote, or
        ``{symbol, exchange, error}`` when OpenAlgo could not quote it.
        Raises GatewayError when the request itself fails.
        """
        keys = [("quote", s.strip().upper(), e.strip().upper()) for s, e in items]
        found: dict[tuple[str, ...], dict[str, Any]] = {}
        missing: list[tuple[str, ...]] = []
        for key in keys:
            cached = self._quotes.get(key)
            if cached is not None:
                found[key] = {**cached, "cached": True}
            elif key not in missing:
                missing.append(key)
        if missing:
            fetch = getattr(self._gateway, "multi_quotes", None)
            if fetch is None:
                raise ValueError("multi-symbol quotes are not available in this build")
            rows = await fetch(items=[(k[1], k[2]) for k in missing])
            stamp = self._stamp()
            for row in rows:
                key = ("quote", str(row.get("symbol")), str(row.get("exchange")))
                if row.get("error"):
                    found[key] = dict(row)
                    continue
                result = {**row, **stamp}
                self._quotes.put(key, result)
                found[key] = {**result, "cached": False}
        return [
            found.get(key) or {"symbol": key[1], "exchange": key[2], "error": "no quote returned"}
            for key in keys
        ]

    async def get_symbol_info(self, symbol: str, exchange: str) -> dict[str, Any]:
        """Reference data of one instrument (tick size, lot size, name, type), cached."""
        key = ("symbol", symbol.strip().upper(), exchange.strip().upper())
        cached = self._searches.get(key)
        if cached is not None:
            return {**cached, "cached": True}
        fetch = getattr(self._gateway, "symbol_info", None)
        if fetch is None:
            raise ValueError("symbol information is not available in this build")
        info = await fetch(symbol=key[1], exchange=key[2])
        result = {**info, **self._stamp()}
        self._searches.put(key, result)
        return {**result, "cached": False}

    async def get_expiries(
        self, symbol: str, exchange: str, instrument_type: str
    ) -> dict[str, Any]:
        """Listed expiry dates of an F&O underlying, soonest first, cached."""
        kind = instrument_type.strip().lower()
        key = ("expiry", symbol.strip().upper(), exchange.strip().upper(), kind)
        cached = self._searches.get(key)
        if cached is not None:
            return {**cached, "cached": True}
        fetch = getattr(self._gateway, "expiry_dates", None)
        if fetch is None:
            raise ValueError("expiry dates are not available in this build")
        dates = await fetch(symbol=key[1], exchange=key[2], instrument_type=kind)
        result = {
            "symbol": key[1],
            "exchange": key[2],
            "instrument_type": kind,
            "expiries": list(dates),
            "count": len(dates),
            **self._stamp(),
        }
        self._searches.put(key, result)
        return {**result, "cached": False}

    def clear(self) -> None:
        """Forget every cached answer (for example after the API key changes)."""
        self._quotes.clear()
        self._searches.clear()

    def _lock(self, key: tuple[str, ...]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            if len(self._locks) > MAX_ENTRIES * 2:
                # Drop idle locks so the dict stays bounded like the caches.
                self._locks = {k: v for k, v in self._locks.items() if v.locked()}
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _stamp(self) -> dict[str, Any]:
        ts = int(self._wall().timestamp())
        return {"fetched_at": ts, "fetched_at_ist": ist_label(ts, intraday=True)}


def get_market_service(state: Any) -> MarketService:
    """The app's MarketService, built on first use from ``state.gateway``.

    Lazy so app startup needs no change; ``state`` is ``app.state``.
    """
    service = getattr(state, "market_service", None)
    if service is None:
        clock = getattr(state, "copilot_clock", None)
        service = MarketService(state.gateway, wall_clock=clock)
        state.market_service = service
    return service  # type: ignore[no-any-return]
