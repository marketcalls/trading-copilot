"""DataGateway: result mapping, client lifecycle, and the real SDK under respx."""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

import httpx
import pandas as pd
import pytest
import respx

from app.adapters.openalgo.errors import (
    INVALID_REQUEST,
    INVALID_RESPONSE,
    NOT_CONFIGURED,
    RATE_LIMITED,
    GatewayError,
    clean_message,
)
from app.adapters.openalgo.gateway import Credentials, DataGateway
from app.adapters.openalgo.ratelimit import RateLimiter
from tests.fixtures.fake_openalgo import (
    FAKE_API_KEY,
    NO_SLEEP_LIMITS,
    FakeFactory,
    FakeOpenAlgo,
    load_fixture,
)

HOST = "http://127.0.0.1:5000"

# openalgo 2.4.1 itself calls set_index(inplace=True), which pandas 3 flags.
pytestmark = pytest.mark.filterwarnings("ignore:The inplace keyword")


class StaticSource:
    def __init__(self, key: str | None = FAKE_API_KEY, host: str = HOST) -> None:
        self.key = key
        self.host = host
        self.loads = 0
        self.marks = 0

    def load(self) -> Credentials:
        self.loads += 1
        if not self.key:
            raise GatewayError(NOT_CONFIGURED, "No OpenAlgo API key is saved.")
        return Credentials(host=self.host, api_key=self.key)

    def mark_used(self) -> None:
        self.marks += 1


def _gateway(fake: FakeOpenAlgo, source: StaticSource | None = None) -> tuple[DataGateway, Any]:
    factory = FakeFactory(fake)
    gw = DataGateway(
        source or StaticSource(), limiter=RateLimiter(NO_SLEEP_LIMITS), client_factory=factory
    )
    return gw, factory


def _history(gw: DataGateway, **overrides: Any) -> Any:
    params: dict[str, Any] = {
        "symbol": "reliance",
        "exchange": "nse",
        "interval": "D",
        "start_date": date(2026, 12, 1),
        "end_date": date(2026, 12, 11),
    }
    params.update(overrides)
    return asyncio.run(gw.history(**params))


def test_intervals_returns_all_groups() -> None:
    gw, _ = _gateway(FakeOpenAlgo())
    groups = asyncio.run(gw.intervals())
    assert list(groups) == ["seconds", "minutes", "hours", "days", "weeks", "months"]
    assert groups["hours"] == ["1h"]
    assert groups["weeks"] == []


def test_history_normalises_and_uppercases() -> None:
    fake = FakeOpenAlgo()
    gw, _ = _gateway(fake)
    rows = _history(gw)
    assert len(rows) == 9  # 9 weekdays from 1 to 11 Dec 2026
    assert all(isinstance(r["ts"], int) for r in rows)
    call = fake.history_calls[0]
    assert (call.symbol, call.exchange) == ("RELIANCE", "NSE")
    assert (call.start_date, call.end_date) == (date(2026, 12, 1), date(2026, 12, 11))


SDK_ERRORS = [
    "timeout_error",
    "connection_error",
    "http_error",
    "api_error",
    "json_error",
    "unknown_error",
    "processing_error",
    "no_data",
]


@pytest.mark.parametrize("error_type", SDK_ERRORS)
def test_every_sdk_error_type_maps_to_gateway_error(error_type: str) -> None:
    fake = FakeOpenAlgo()
    fake.queue_error(error_type, f"simulated {error_type}")
    gw, _ = _gateway(fake)
    with pytest.raises(GatewayError) as info:
        _history(gw)
    assert info.value.error_type == error_type
    assert info.value.message == f"simulated {error_type}"


@pytest.mark.parametrize("error_type", SDK_ERRORS[:6])
def test_intervals_error_dicts_map(error_type: str) -> None:
    fake = FakeOpenAlgo()
    fake.intervals_queue.append({"status": "error", "message": "x", "error_type": error_type})
    gw, _ = _gateway(fake)
    with pytest.raises(GatewayError) as info:
        asyncio.run(gw.intervals())
    assert info.value.error_type == error_type


def test_empty_frame_is_no_data_and_bad_shapes_are_invalid() -> None:
    fake = FakeOpenAlgo()
    fake.history_queue.append(pd.DataFrame())
    fake.history_queue.append(["not", "a", "frame"])
    fake.history_queue.append({"status": "success", "data": []})
    gw, _ = _gateway(fake)
    with pytest.raises(GatewayError) as info:
        _history(gw)
    assert info.value.is_no_data
    for _ in range(2):
        with pytest.raises(GatewayError) as info:
            _history(gw)
        assert info.value.error_type == INVALID_RESPONSE


def test_intervals_without_data_is_invalid_response() -> None:
    fake = FakeOpenAlgo()
    fake.intervals_queue.append({"status": "success"})
    gw, _ = _gateway(fake)
    with pytest.raises(GatewayError) as info:
        asyncio.run(gw.intervals())
    assert info.value.error_type == INVALID_RESPONSE


def test_frame_missing_columns_is_processing_error() -> None:
    fake = FakeOpenAlgo()
    fake.history_queue.append(pd.DataFrame({"open": [1.0]}, index=pd.DatetimeIndex(["2026-01-02"])))
    gw, _ = _gateway(fake)
    with pytest.raises(GatewayError) as info:
        _history(gw)
    assert info.value.error_type == "processing_error"


def test_429_answers_are_retried_then_succeed() -> None:
    fake = FakeOpenAlgo()
    fake.queue_error("http_error", "HTTP 429: Too Many Requests", code=429)
    fake.queue_error("api_error", "Broker busy, please retry")
    gw, _ = _gateway(fake)
    assert len(_history(gw)) == 9
    assert len(fake.history_calls) == 3


def test_persistent_429_becomes_rate_limited() -> None:
    fake = FakeOpenAlgo()
    for _ in range(5):
        fake.queue_error("http_error", "HTTP 429: Too Many Requests", code=429)
    gw, _ = _gateway(fake)
    with pytest.raises(GatewayError) as info:
        _history(gw)
    assert info.value.error_type == RATE_LIMITED
    assert len(fake.history_calls) == 4


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"symbol": "bad symbol!"}, "symbol"),
        ({"exchange": "NASDAQ"}, "exchange"),
        ({"interval": "7m"}, "interval"),
        ({"interval": "Q"}, "database"),
        ({"start_date": date(2026, 12, 12)}, "after"),
    ],
)
def test_invalid_requests_never_reach_the_sdk(overrides: dict[str, Any], fragment: str) -> None:
    fake = FakeOpenAlgo()
    gw, _ = _gateway(fake)
    with pytest.raises(GatewayError) as info:
        _history(gw, **overrides)
    assert info.value.error_type == INVALID_REQUEST
    assert fragment in info.value.message
    assert fake.history_calls == []


def test_hourly_display_spelling_is_accepted() -> None:
    fake = FakeOpenAlgo()
    gw, _ = _gateway(fake)
    _history(gw, interval="1H", start_date=date(2026, 12, 15), end_date=date(2026, 12, 15))
    assert fake.history_calls[0].interval == "1h"


def test_not_configured_when_no_key() -> None:
    fake = FakeOpenAlgo()
    gw, factory = _gateway(fake, StaticSource(key=None))
    with pytest.raises(GatewayError) as info:
        asyncio.run(gw.intervals())
    assert info.value.error_type == NOT_CONFIGURED
    assert factory.builds == []


def test_client_is_built_once_and_rebuilt_after_invalidate() -> None:
    fake = FakeOpenAlgo()
    source = StaticSource()
    gw, factory = _gateway(fake, source)
    asyncio.run(gw.intervals())
    asyncio.run(gw.intervals())
    assert len(factory.builds) == 1
    source.host = "http://127.0.0.1:5001"
    gw.invalidate()
    assert fake.closed == 1
    asyncio.run(gw.intervals())
    assert factory.builds == [HOST, "http://127.0.0.1:5001"]


def test_success_marks_key_used_but_throttled() -> None:
    source = StaticSource()
    gw, _ = _gateway(FakeOpenAlgo(), source)
    asyncio.run(gw.intervals())
    asyncio.run(gw.intervals())
    assert source.marks == 1


def test_close_refuses_further_calls() -> None:
    fake = FakeOpenAlgo()
    gw, _ = _gateway(fake)
    asyncio.run(gw.intervals())
    asyncio.run(gw.aclose())
    assert fake.closed == 1
    with pytest.raises(GatewayError):
        asyncio.run(gw.intervals())


def test_credentials_repr_hides_key() -> None:
    assert FAKE_API_KEY not in repr(Credentials(host=HOST, api_key=FAKE_API_KEY))


def test_clean_message_redacts_and_truncates() -> None:
    assert "abc123" not in clean_message('HTTP 400: {"apikey": "abc123"}')
    assert len(clean_message("x" * 1000)) == 300


# The real SDK over a mocked transport: proves the mapping against SDK code.


def _real_gateway() -> DataGateway:
    return DataGateway(StaticSource(), limiter=RateLimiter(NO_SLEEP_LIMITS))


@respx.mock(assert_all_mocked=True)
def test_real_sdk_intervals_and_history(respx_mock: respx.MockRouter) -> None:
    respx_mock.post(f"{HOST}/api/v1/intervals").respond(json=load_fixture("intervals_sample.json"))
    respx_mock.post(f"{HOST}/api/v1/history").respond(json=load_fixture("history_5m.json"))
    gw = _real_gateway()
    try:
        assert asyncio.run(gw.intervals())["minutes"][0] == "1m"
        rows = asyncio.run(
            gw.history(
                symbol="RELIANCE",
                exchange="NSE",
                interval="5m",
                start_date=date(2026, 12, 11),
                end_date=date(2026, 12, 11),
            )
        )
    finally:
        gw.close()
    raw = load_fixture("history_5m.json")["data"]
    assert [r["ts"] for r in rows] == [r["timestamp"] for r in raw]


@respx.mock(assert_all_mocked=True)
def test_real_sdk_429_is_retried(respx_mock: respx.MockRouter) -> None:
    route = respx_mock.post(f"{HOST}/api/v1/history")
    route.side_effect = [
        httpx.Response(429, json={"status": "error", "message": "Broker is busy"}),
        httpx.Response(200, json=load_fixture("history_D.json")),
    ]
    gw = _real_gateway()
    try:
        rows = asyncio.run(
            gw.history(
                symbol="RELIANCE",
                exchange="NSE",
                interval="D",
                start_date=date(2026, 11, 30),
                end_date=date(2026, 12, 11),
            )
        )
    finally:
        gw.close()
    assert route.call_count == 2
    assert len(rows) == 10


@respx.mock(assert_all_mocked=True)
def test_real_sdk_http_and_connection_errors(respx_mock: respx.MockRouter) -> None:
    respx_mock.post(f"{HOST}/api/v1/history").respond(500, text="Unsupported timeframe")
    respx_mock.post(f"{HOST}/api/v1/intervals").mock(side_effect=httpx.ConnectError("refused"))
    gw = _real_gateway()
    try:
        with pytest.raises(GatewayError) as info:
            asyncio.run(
                gw.history(
                    symbol="RELIANCE",
                    exchange="NSE",
                    interval="W",
                    start_date=date(2026, 11, 30),
                    end_date=date(2026, 12, 11),
                )
            )
        assert info.value.error_type == "http_error"
        assert "Unsupported timeframe" in info.value.message
        with pytest.raises(GatewayError) as info:
            asyncio.run(gw.intervals())
        assert info.value.error_type == "connection_error"
    finally:
        gw.close()


@respx.mock(assert_all_mocked=True)
def test_real_sdk_sends_key_only_in_body(respx_mock: respx.MockRouter) -> None:
    route = respx_mock.post(f"{HOST}/api/v1/intervals").respond(
        json=load_fixture("intervals_sample.json")
    )
    gw = _real_gateway()
    try:
        asyncio.run(gw.intervals())
    finally:
        gw.close()
    request = route.calls.last.request
    assert FAKE_API_KEY not in str(request.url)
    assert b'"apikey"' in request.content


# Acceptance fix D8: a broker auth failure is one plain sentence, not raw JSON.


def test_broker_auth_failure_maps_to_an_expired_session() -> None:
    from app.adapters.openalgo.errors import (
        BROKER_SESSION,
        BROKER_SESSION_MESSAGE,
        from_sdk_error,
        is_broker_auth_failure,
    )

    raw = (
        'HTTP 500: {"message":"Error fetching historical data: API Error: Incorrect '
        '`api_key` or `access_token`.","status":"error"}'
    )
    err = from_sdk_error({"status": "error", "error_type": "http_error", "message": raw})
    assert err.error_type == BROKER_SESSION
    assert err.message == BROKER_SESSION_MESSAGE
    assert "{" not in err.message and not err.is_retryable
    assert is_broker_auth_failure("Incorrect api_key or access_token")
    # The app's own OpenAlgo key being wrong is a different fix (Settings).
    other = from_sdk_error(
        {"status": "error", "error_type": "api_error", "message": "Invalid openalgo apikey"}
    )
    assert other.error_type == "api_error"
    assert not is_broker_auth_failure("Invalid openalgo apikey")
