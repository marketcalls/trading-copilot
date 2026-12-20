"""DataGateway.quotes and .search: the read-only market data and reference calls."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

from app.adapters.openalgo.errors import INVALID_REQUEST, INVALID_RESPONSE, GatewayError
from app.adapters.openalgo.gateway import MAX_SEARCH_RESULTS, Credentials, DataGateway
from app.adapters.openalgo.ratelimit import RateLimiter
from tests.fixtures.fake_openalgo import FAKE_API_KEY, NO_SLEEP_LIMITS, FakeFactory, FakeOpenAlgo


class _Source:
    def load(self) -> Credentials:
        return Credentials(host="http://127.0.0.1:5000", api_key=FAKE_API_KEY)

    def mark_used(self) -> None:
        pass


@dataclass
class MarketFake(FakeOpenAlgo):
    """FakeOpenAlgo plus the SDK's quotes() and search(), answering like OpenAlgo."""

    quote_answer: Any = None
    search_answer: Any = None
    quote_calls: list[dict[str, Any]] = field(default_factory=list)
    search_calls: list[dict[str, Any]] = field(default_factory=list)

    def quotes(self, *, symbol: str, exchange: str, **kwargs: Any) -> Any:
        self.quote_calls.append({"symbol": symbol, "exchange": exchange, **kwargs})
        if self.quote_answer is not None:
            return self.quote_answer
        return {
            "status": "success",
            "data": {
                "open": 1172.0,
                "high": 1196.6,
                "low": 1163.3,
                "ltp": 1187.75,
                "ask": 1188.0,
                "bid": 1187.85,
                "prev_close": 1165.7,
                "volume": 14414545,
            },
        }

    def search(self, *, query: str, exchange: str | None = None, **kwargs: Any) -> Any:
        self.search_calls.append({"query": query, "exchange": exchange, **kwargs})
        if self.search_answer is not None:
            return self.search_answer
        return {
            "status": "success",
            "message": "Found 1 matching symbols",
            "data": [
                {
                    "symbol": "RELIANCE",
                    "brsymbol": "RELIANCE-EQ",
                    "name": "RELIANCE INDUSTRIES LTD",
                    "exchange": "NSE",
                    "brexchange": "NSE",
                    "token": "2885",
                    "expiry": "",
                    "strike": -1.0,
                    "lotsize": 1,
                    "instrumenttype": "",
                    "tick_size": 0.1,
                    "freeze_qty": 1,
                }
            ],
        }


def _gateway(fake: MarketFake) -> DataGateway:
    return DataGateway(
        _Source(), limiter=RateLimiter(NO_SLEEP_LIMITS), client_factory=FakeFactory(fake)
    )


def test_quotes_maps_the_documented_fields() -> None:
    fake = MarketFake()
    quote = asyncio.run(_gateway(fake).quotes(symbol="reliance", exchange="nse"))
    assert quote == {
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "ltp": 1187.75,
        "open": 1172.0,
        "high": 1196.6,
        "low": 1163.3,
        "prev_close": 1165.7,
        "bid": 1187.85,
        "ask": 1188.0,
        "volume": 14414545.0,
        "oi": None,
    }
    assert fake.quote_calls == [{"symbol": "RELIANCE", "exchange": "NSE"}]


@pytest.mark.parametrize("bad", [None, "abc", float("nan"), float("inf"), -1, True])
def test_malformed_quote_fields_become_none(bad: object) -> None:
    fake = MarketFake(quote_answer={"status": "success", "data": {"ltp": bad, "volume": 10}})
    quote = asyncio.run(_gateway(fake).quotes(symbol="X", exchange="NSE"))
    assert quote["ltp"] is None and quote["volume"] == 10.0


def test_quote_errors() -> None:
    fake = MarketFake(quote_answer={"status": "error", "message": "Symbol not found"})
    with pytest.raises(GatewayError):
        asyncio.run(_gateway(fake).quotes(symbol="NOPE", exchange="NSE"))
    fake = MarketFake(quote_answer={"status": "success", "data": []})
    with pytest.raises(GatewayError) as info:
        asyncio.run(_gateway(fake).quotes(symbol="X", exchange="NSE"))
    assert info.value.error_type == INVALID_RESPONSE
    with pytest.raises(GatewayError) as info:
        asyncio.run(_gateway(MarketFake()).quotes(symbol="X", exchange="LSE"))
    assert info.value.error_type == INVALID_REQUEST


def test_search_keeps_reference_fields_only() -> None:
    fake = MarketFake()
    results = asyncio.run(_gateway(fake).search(query="  reli  ance ", exchange="nse"))
    assert results == [
        {
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "name": "RELIANCE INDUSTRIES LTD",
            "instrument_type": None,
            "lot_size": 1,
            "tick_size": 0.1,
            "expiry": None,
            "strike": None,
        }
    ]
    assert fake.search_calls == [{"query": "reli ance", "exchange": "NSE"}]
    assert "token" not in results[0] and "brsymbol" not in results[0]


def test_search_without_exchange_and_with_no_match() -> None:
    fake = MarketFake(search_answer={"status": "success", "message": "none", "data": []})
    assert asyncio.run(_gateway(fake).search(query="ZZZ")) == []
    assert fake.search_calls == [{"query": "ZZZ", "exchange": None}]


def test_search_is_capped_and_skips_malformed_rows() -> None:
    rows: list[Any] = [{"symbol": f"S{i}", "exchange": "NSE"} for i in range(80)]
    rows[:0] = ["junk", {"symbol": "NOEXCHANGE"}, {"exchange": "NSE"}]
    fake = MarketFake(search_answer={"status": "success", "data": rows})
    results = asyncio.run(_gateway(fake).search(query="S"))
    assert len(results) == MAX_SEARCH_RESULTS
    assert results[0]["symbol"] == "S0"


@pytest.mark.parametrize("query", ["", "   ", "a" * 65, "drop;table", "<script>"])
def test_search_refuses_bad_queries_without_calling_openalgo(query: str) -> None:
    fake = MarketFake()
    with pytest.raises(GatewayError) as info:
        asyncio.run(_gateway(fake).search(query=query))
    assert info.value.error_type == INVALID_REQUEST
    assert fake.search_calls == []


def test_search_error_and_bad_shape() -> None:
    fake = MarketFake(search_answer={"status": "error", "message": "Invalid openalgo apikey"})
    with pytest.raises(GatewayError):
        asyncio.run(_gateway(fake).search(query="RELIANCE"))
    fake = MarketFake(search_answer={"status": "success", "data": {"symbol": "X"}})
    with pytest.raises(GatewayError) as info:
        asyncio.run(_gateway(fake).search(query="RELIANCE"))
    assert info.value.error_type == INVALID_RESPONSE
