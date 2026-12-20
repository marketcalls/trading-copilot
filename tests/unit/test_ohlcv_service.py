"""OHLCV cache: gap-only fetching, coverage, tail refresh, resampling.

Uses the real SQLite schema (db fixture), the real DataGateway and a fake SDK
client with a controllable clock. No network.
"""

from __future__ import annotations

import asyncio
import itertools
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.openalgo.exchanges import ist_date, ist_day_end, ist_day_start
from app.adapters.openalgo.gateway import Credentials, DataGateway
from app.adapters.openalgo.ratelimit import RateLimiter
from app.db.models import FetchLog
from app.db.repositories import ohlcv as ohlcv_repo
from app.db.repositories import timeframes as timeframes_repo
from app.db.repositories.ohlcv import SeriesKey
from app.services import timeframe_service
from app.services.ohlcv_service import BarsRequestError, BarsResult, OhlcvService
from app.services.settings_service import SettingsService
from tests.fixtures.fake_openalgo import (
    FAKE_API_KEY,
    NO_SLEEP_LIMITS,
    FakeFactory,
    FakeOpenAlgo,
    load_fixture,
)

# Wed 16 Dec 2026, 12:00 IST (market open).
NOW = datetime(2026, 12, 16, 6, 30, tzinfo=UTC)


class _Source:
    def load(self) -> Credentials:
        return Credentials(host="http://127.0.0.1:5000", api_key=FAKE_API_KEY)

    def mark_used(self) -> None:
        pass


@pytest.fixture
def fake() -> FakeOpenAlgo:
    return FakeOpenAlgo(now=NOW)


@pytest.fixture
def service(fake: FakeOpenAlgo) -> OhlcvService:
    gateway = DataGateway(
        _Source(), limiter=RateLimiter(NO_SLEEP_LIMITS), client_factory=FakeFactory(fake)
    )
    return OhlcvService(gateway, clock=lambda: fake.now)


def get(
    service: OhlcvService,
    db: Session,
    interval: str,
    start: date,
    end: date,
    *,
    symbol: str = "RELIANCE",
    exchange: str = "NSE",
    request_id: str | None = None,
) -> BarsResult:
    return asyncio.run(
        service.get_bars(
            db,
            symbol,
            exchange,
            interval,
            ist_day_start(start),
            ist_day_end(end),
            request_id=request_id,
        )
    )


def _spans(db: Session, interval: str) -> list[tuple[date, date, bool]]:
    key = SeriesKey("RELIANCE", "NSE", interval)
    return [
        (ist_date(c.start_ts), ist_date(c.end_ts), c.is_final)
        for c in ohlcv_repo.list_coverage(db, key)
    ]


def test_repeat_request_makes_zero_sdk_calls(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    first = get(service, db, "D", date(2026, 11, 2), date(2026, 12, 16))
    expected_days = fake.trading_days(date(2026, 11, 2), date(2026, 12, 16))
    assert first.stats.openalgo_calls == 1
    assert len(first.bars) == len(expected_days)
    assert first.stats.cache_hits == 0

    second = get(service, db, "D", date(2026, 11, 2), date(2026, 12, 16))
    assert second.stats.openalgo_calls == 0
    assert second.stats.cache_hits == len(expected_days)
    assert second.bars == first.bars
    assert len(fake.history_calls) == 1


def test_bars_are_sorted_unique_integer_utc_seconds(service: OhlcvService, db: Session) -> None:
    bars = get(service, db, "1h", date(2026, 12, 14), date(2026, 12, 16)).bars
    times = [b["time"] for b in bars]
    assert times == sorted(set(times))
    assert all(isinstance(t, int) for t in times)
    assert set(bars[0]) == {"time", "open", "high", "low", "close", "volume", "oi"}


def test_widening_fetches_only_the_missing_part(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16))
    wider = get(service, db, "D", date(2026, 11, 1), date(2026, 12, 16))
    assert wider.stats.openalgo_calls == 1
    call = fake.history_calls[-1]
    assert (call.start_date, call.end_date) == (date(2026, 11, 1), date(2026, 11, 30))
    assert wider.stats.cache_hits == len(fake.trading_days(date(2026, 12, 1), date(2026, 12, 16)))
    # Both ends widened at once: two gaps, two calls.
    get(service, db, "D", date(2026, 10, 1), date(2026, 12, 16))
    assert fake.history_calls[-1].end_date == date(2026, 10, 31)


def test_no_data_gap_is_recorded_and_not_refetched(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    weekend = get(service, db, "D", date(2026, 12, 12), date(2026, 12, 13))
    assert weekend.bars == [] and weekend.stats.no_data_ranges == 1
    assert _spans(db, "D") == [(date(2026, 12, 12), date(2026, 12, 13), True)]
    again = get(service, db, "D", date(2026, 12, 12), date(2026, 12, 13))
    assert again.stats.openalgo_calls == 0
    log = db.scalars(select(FetchLog)).all()
    assert [entry.status for entry in log] == ["no_data"]


def test_intraday_tail_refreshes_after_five_minutes(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    first = get(service, db, "1h", date(2026, 12, 14), date(2026, 12, 16))
    assert _spans(db, "1h") == [
        (date(2026, 12, 14), date(2026, 12, 15), True),
        (date(2026, 12, 16), date(2026, 12, 16), False),
    ]
    fake.advance(minutes=3)
    assert get(service, db, "1h", date(2026, 12, 14), date(2026, 12, 16)).stats.openalgo_calls == 0

    fake.advance(minutes=78)  # 13:21 IST: the 12:15 and 13:15 bars now exist
    refreshed = get(service, db, "1h", date(2026, 12, 14), date(2026, 12, 16))
    assert refreshed.stats.openalgo_calls == 1
    call = fake.history_calls[-1]
    assert (call.start_date, call.end_date) == (date(2026, 12, 16), date(2026, 12, 16))
    assert len(refreshed.bars) == len(first.bars) + 2
    # The refreshed tail is fresh again.
    assert get(service, db, "1h", date(2026, 12, 14), date(2026, 12, 16)).stats.openalgo_calls == 0


def test_daily_tail_refreshes_only_after_session_close(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16))
    fake.advance(hours=3)  # 15:00 IST, before the NSE close
    assert get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16)).stats.openalgo_calls == 0
    fake.advance(hours=1)  # 16:00 IST, after the close
    after = get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16))
    assert after.stats.openalgo_calls == 1
    assert fake.history_calls[-1].start_date == date(2026, 12, 16)
    fake.advance(minutes=30)
    assert get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16)).stats.openalgo_calls == 0


def test_next_day_turns_yesterdays_tail_final(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    get(service, db, "1h", date(2026, 12, 14), date(2026, 12, 16))
    fake.advance(days=1)  # Thu 12:00 IST
    get(service, db, "1h", date(2026, 12, 14), date(2026, 12, 17))
    assert _spans(db, "1h") == [
        (date(2026, 12, 14), date(2026, 12, 16), True),
        (date(2026, 12, 17), date(2026, 12, 17), False),
    ]


def test_before_the_open_the_last_session_is_part_of_the_tail(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    fake.now = datetime(2026, 12, 14, 2, 30, tzinfo=UTC)  # Mon 08:00 IST
    get(service, db, "1h", date(2026, 12, 9), date(2026, 12, 14))
    assert _spans(db, "1h") == [
        (date(2026, 12, 9), date(2026, 12, 10), True),
        (date(2026, 12, 11), date(2026, 12, 14), False),
    ]


def test_long_ranges_are_chunked(service: OhlcvService, db: Session, fake: FakeOpenAlgo) -> None:
    result = get(service, db, "D", date(2024, 12, 1), date(2026, 12, 16))
    assert result.stats.openalgo_calls == 3
    calls = fake.history_calls
    assert all((c.end_date - c.start_date).days < 365 for c in calls)
    for a, b in itertools.pairwise(calls):
        assert b.start_date == a.end_date + timedelta(days=1)
    assert calls[0].start_date == date(2024, 12, 1) and calls[-1].end_date == date(2026, 12, 16)

    fake.history_calls.clear()
    get(service, db, "1h", date(2026, 10, 1), date(2026, 12, 16))
    assert len(fake.history_calls) == 3  # 77 days in 30-day chunks
    assert all((c.end_date - c.start_date).days < 30 for c in fake.history_calls)


def test_too_many_chunks_is_refused_without_calls(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    with pytest.raises(BarsRequestError, match="shorter range"):
        get(service, db, "1m", date(2020, 1, 1), date(2026, 12, 16))
    assert fake.history_calls == []


def test_error_is_logged_without_coverage_and_retried_next_time(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    fake.queue_error("connection_error", "Failed to connect to the server.")
    failed = get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16))
    assert failed.bars == []
    assert failed.stats.errors == [
        {"error_type": "connection_error", "message": "Failed to connect to the server."}
    ]
    assert _spans(db, "D") == []
    entry = db.scalars(select(FetchLog)).one()
    assert (entry.status, entry.error_type) == ("error", "connection_error")

    retry = get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16))
    assert retry.stats.openalgo_calls == 1 and retry.bars


def test_error_stops_remaining_chunks(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    fake.queue_error("api_error", "Invalid openalgo apikey")
    result = get(service, db, "D", date(2024, 12, 1), date(2026, 12, 16))
    assert result.stats.openalgo_calls == 1
    assert len(fake.history_calls) == 1


def test_fetch_log_carries_request_id(service: OhlcvService, db: Session) -> None:
    get(service, db, "D", date(2024, 12, 1), date(2026, 12, 16), request_id="req-1")
    get(service, db, "D", date(2024, 12, 1), date(2026, 12, 16), request_id="req-2")
    assert ohlcv_repo.count_fetches_for_request(db, "req-1") == 3
    assert ohlcv_repo.count_fetches_for_request(db, "req-2") == 0


def test_weekly_is_resampled_from_cached_daily(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    weekly = get(service, db, "W", date(2026, 12, 2), date(2026, 12, 16))
    assert weekly.source == "resampled"
    assert {c.interval for c in fake.history_calls} == {"D"}
    call = fake.history_calls[0]
    assert (call.start_date, call.end_date) == (date(2026, 11, 30), date(2026, 12, 16))
    stamps = [ist_date(b["time"]) for b in weekly.bars]
    assert stamps == [date(2026, 11, 30), date(2026, 12, 7), date(2026, 12, 14)]
    assert weekly.last_incomplete is True

    daily = get(service, db, "D", date(2026, 12, 7), date(2026, 12, 11))
    week = weekly.bars[1]
    assert week["open"] == daily.bars[0]["open"]
    assert week["close"] == daily.bars[-1]["close"]
    assert week["high"] == max(b["high"] for b in daily.bars)
    assert week["low"] == min(b["low"] for b in daily.bars)
    assert week["volume"] == sum(b["volume"] for b in daily.bars)
    assert daily.stats.openalgo_calls == 0  # shared D cache

    assert get(service, db, "W", date(2026, 12, 2), date(2026, 12, 16)).stats.openalgo_calls == 0


def test_monthly_widens_to_month_start(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    monthly = get(service, db, "M", date(2026, 10, 15), date(2026, 12, 16))
    assert fake.history_calls[0].start_date == date(2026, 10, 1)
    assert [ist_date(b["time"]) for b in monthly.bars] == [
        date(2026, 10, 1),
        date(2026, 11, 2),  # 1 Nov 2026 is a Sunday
        date(2026, 12, 1),
    ]


def test_future_range_makes_no_call(service: OhlcvService, db: Session, fake: FakeOpenAlgo) -> None:
    result = get(service, db, "D", date(2026, 12, 20), date(2026, 12, 31))
    assert result.bars == [] and fake.history_calls == []


def test_range_past_today_is_clamped(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    get(service, db, "D", date(2026, 12, 1), date(2027, 1, 31))
    assert fake.history_calls[-1].end_date == date(2026, 12, 16)
    assert max(end for _, end, _ in _spans(db, "D")) == date(2026, 12, 16)


@pytest.mark.parametrize(
    ("args", "fragment"),
    [
        ({"exchange": "NASDAQ"}, "exchange"),
        ({"symbol": "BAD SYMBOL"}, "symbol"),
        ({"interval": "Y"}, "database"),
        ({"interval": "7m"}, "interval"),
    ],
)
def test_invalid_requests(service: OhlcvService, db: Session, args: Any, fragment: str) -> None:
    params = {"symbol": "RELIANCE", "exchange": "NSE", "interval": "D"} | args
    with pytest.raises(BarsRequestError, match=fragment):
        asyncio.run(service.get_bars(db, from_ts=0, to_ts=100, **params))
    with pytest.raises(BarsRequestError, match="after"):
        asyncio.run(service.get_bars(db, "RELIANCE", "NSE", "D", 100, 50))


def test_discovered_timeframes_gate_requests(service: OhlcvService, db: Session) -> None:
    timeframe_service.apply_discovery(
        db, load_fixture("intervals_sample.json")["data"], SettingsService()
    )
    with pytest.raises(BarsRequestError, match="not offered"):
        get(service, db, "2h", date(2026, 12, 1), date(2026, 12, 16))
    row = timeframes_repo.get_by_code(db, "5m")
    assert row is not None
    row.available = False
    db.commit()
    with pytest.raises(BarsRequestError, match="not available"):
        get(service, db, "5m", date(2026, 12, 1), date(2026, 12, 16))
    assert get(service, db, "W", date(2026, 12, 1), date(2026, 12, 16)).source == "resampled"


def test_overlapping_requests_keep_coverage_merged(service: OhlcvService, db: Session) -> None:
    get(service, db, "D", date(2026, 9, 1), date(2026, 9, 30))
    get(service, db, "D", date(2026, 10, 1), date(2026, 10, 31))
    get(service, db, "D", date(2026, 9, 15), date(2026, 10, 15))
    assert _spans(db, "D") == [(date(2026, 9, 1), date(2026, 10, 31), True)]
