"""MarketService: cached quotes and symbol search over the gateway."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.adapters.openalgo.errors import GatewayError
from app.services.market_service import MAX_ENTRIES, MarketService, get_market_service

NOW = datetime(2026, 12, 16, 6, 30, tzinfo=UTC)  # 12:00 IST


class FakeGateway:
    def __init__(self) -> None:
        self.quote_calls: list[tuple[str, str]] = []
        self.search_calls: list[tuple[str, str | None]] = []
        self.fail_next = False
        self.ltp = 100.0

    async def quotes(self, *, symbol: str, exchange: str) -> dict[str, Any]:
        self.quote_calls.append((symbol, exchange))
        await asyncio.sleep(0)
        if self.fail_next:
            self.fail_next = False
            raise GatewayError("connection_error", "OpenAlgo is not reachable")
        return {"symbol": symbol, "exchange": exchange, "ltp": self.ltp}

    async def search(self, *, query: str, exchange: str | None = None) -> list[dict[str, Any]]:
        self.search_calls.append((query, exchange))
        return [{"symbol": query.upper(), "exchange": exchange or "NSE"}]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _service(**kwargs: Any) -> tuple[MarketService, FakeGateway, Clock]:
    gateway, clock = FakeGateway(), Clock()
    return MarketService(gateway, clock=clock, wall_clock=lambda: NOW, **kwargs), gateway, clock


def test_quote_is_cached_for_a_few_seconds() -> None:
    service, gateway, clock = _service()
    first = asyncio.run(service.get_quote("reliance", "nse"))
    assert first == {
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "ltp": 100.0,
        "fetched_at": int(NOW.timestamp()),
        "fetched_at_ist": "2026-12-16 12:00 IST",
        "cached": False,
    }
    gateway.ltp = 101.0
    clock.now += 4
    again = asyncio.run(service.get_quote("RELIANCE", "NSE"))
    assert again["ltp"] == 100.0 and again["cached"] is True
    clock.now += 2  # past the 5 s lifetime
    fresh = asyncio.run(service.get_quote("RELIANCE", "NSE"))
    assert fresh["ltp"] == 101.0 and fresh["cached"] is False
    assert gateway.quote_calls == [("RELIANCE", "NSE"), ("RELIANCE", "NSE")]


def test_errors_are_not_cached() -> None:
    service, gateway, _ = _service()
    gateway.fail_next = True
    with pytest.raises(GatewayError):
        asyncio.run(service.get_quote("INFY", "NSE"))
    assert asyncio.run(service.get_quote("INFY", "NSE"))["ltp"] == 100.0
    assert len(gateway.quote_calls) == 2


def test_concurrent_asks_make_one_call() -> None:
    service, gateway, _ = _service()

    async def many() -> list[dict[str, Any]]:
        return await asyncio.gather(*(service.get_quote("TCS", "NSE") for _ in range(5)))

    results = asyncio.run(many())
    assert len(gateway.quote_calls) == 1
    assert sorted(r["cached"] for r in results) == [False, True, True, True, True]


def test_cached_answers_cannot_be_changed_by_callers() -> None:
    service, _, _ = _service()
    first = asyncio.run(service.get_quote("TCS", "NSE"))
    first["ltp"] = -1
    assert asyncio.run(service.get_quote("TCS", "NSE"))["ltp"] == 100.0


def test_search_is_cached_longer_and_keyed_by_exchange() -> None:
    service, gateway, clock = _service()
    result = asyncio.run(service.search_symbol("  reli  ", "nse"))
    assert result["query"] == "reli" and result["exchange"] == "NSE"
    assert result["count"] == 1 and result["cached"] is False
    clock.now += 200
    assert asyncio.run(service.search_symbol("RELI", "NSE"))["cached"] is True
    asyncio.run(service.search_symbol("RELI"))  # another exchange filter: another entry
    clock.now += 200
    assert asyncio.run(service.search_symbol("reli", "NSE"))["cached"] is False
    assert gateway.search_calls == [("reli", "NSE"), ("RELI", None), ("reli", "NSE")]


def test_cache_is_bounded_and_clearable() -> None:
    service, gateway, _ = _service()

    async def fill() -> None:
        for i in range(MAX_ENTRIES + 10):
            await service.get_quote(f"S{i}", "NSE")

    asyncio.run(fill())
    assert len(service._quotes) == MAX_ENTRIES
    # The oldest entries were dropped first.
    asyncio.run(service.get_quote("S0", "NSE"))
    assert gateway.quote_calls[-1] == ("S0", "NSE")
    service.clear()
    assert len(service._quotes) == 0


def test_get_market_service_is_built_once_from_app_state() -> None:
    state = SimpleNamespace(gateway=FakeGateway(), copilot_clock=lambda: NOW)
    first = get_market_service(state)
    assert get_market_service(state) is first
    assert asyncio.run(first.get_quote("X", "NSE"))["fetched_at"] == int(NOW.timestamp())
