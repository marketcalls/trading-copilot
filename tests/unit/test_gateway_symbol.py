"""DataGateway.symbol_info: the read-only reference-data call (tick size, lot size)."""

from __future__ import annotations

import asyncio

import pytest

from app.adapters.openalgo.errors import INVALID_REQUEST, INVALID_RESPONSE, GatewayError
from app.adapters.openalgo.gateway import Credentials, DataGateway
from app.adapters.openalgo.ratelimit import RateLimiter
from tests.fixtures.fake_openalgo import FAKE_API_KEY, NO_SLEEP_LIMITS, FakeFactory, FakeOpenAlgo


class _Source:
    def load(self) -> Credentials:
        return Credentials(host="http://127.0.0.1:5000", api_key=FAKE_API_KEY)

    def mark_used(self) -> None:
        pass


def _gateway(fake: FakeOpenAlgo) -> DataGateway:
    return DataGateway(
        _Source(), limiter=RateLimiter(NO_SLEEP_LIMITS), client_factory=FakeFactory(fake)
    )


def test_symbol_info_maps_reference_fields_only() -> None:
    fake = FakeOpenAlgo()
    fake.symbols[("NIFTY26DECFUT", "NFO")] = {
        "symbol": "NIFTY26DECFUT",
        "exchange": "NFO",
        "name": "NIFTY",
        "lotsize": 75,
        "instrumenttype": "FUTIDX",
        "tick_size": 0.1,
        "token": "secret-ish-broker-token",
    }
    info = asyncio.run(_gateway(fake).symbol_info(symbol="nifty26decfut", exchange="nfo"))
    assert info == {
        "symbol": "NIFTY26DECFUT",
        "exchange": "NFO",
        "tick_size": 0.1,
        "lot_size": 75,
        "name": "NIFTY",
        "instrument_type": "FUTIDX",
    }
    assert fake.symbol_calls == [("NIFTY26DECFUT", "NFO")]


@pytest.mark.parametrize("bad", [0, -0.05, "abc", None, float("nan"), float("inf")])
def test_malformed_tick_size_becomes_none(bad: object) -> None:
    fake = FakeOpenAlgo()
    fake.symbols[("X", "NSE")] = {"tick_size": bad, "lotsize": "1.5"}
    info = asyncio.run(_gateway(fake).symbol_info(symbol="X", exchange="NSE"))
    assert info["tick_size"] is None
    assert info["lot_size"] is None


def test_unknown_symbol_raises_gateway_error() -> None:
    fake = FakeOpenAlgo(default_tick_size=None)
    with pytest.raises(GatewayError):
        asyncio.run(_gateway(fake).symbol_info(symbol="NOPE", exchange="NSE"))


def test_answer_without_data_is_invalid_response() -> None:
    fake = FakeOpenAlgo()
    fake.symbol_queue.append({"status": "success"})
    with pytest.raises(GatewayError) as info:
        asyncio.run(_gateway(fake).symbol_info(symbol="RELIANCE", exchange="NSE"))
    assert info.value.error_type == INVALID_RESPONSE


def test_invalid_exchange_is_refused_before_any_call() -> None:
    fake = FakeOpenAlgo()
    with pytest.raises(GatewayError) as info:
        asyncio.run(_gateway(fake).symbol_info(symbol="RELIANCE", exchange="MOON"))
    assert info.value.error_type == INVALID_REQUEST
    assert fake.symbol_calls == []


def test_sdk_method_name_itself_is_not_exposed() -> None:
    gateway = _gateway(FakeOpenAlgo())
    assert not hasattr(gateway, "symbol")
    # search is allow-listed since Phase 5 (test_gateway_market.py); the
    # other reference and depth calls of DataAPI stay unreachable.
    for name in ("instruments", "expiry", "depth", "multiquotes", "syntheticfuture"):
        assert not hasattr(gateway, name)
