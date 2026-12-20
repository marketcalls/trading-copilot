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
    # The tail is today; the request also re-asks for the last cached final
    # session (15 Dec) as the sentinel overlap.
    assert (call.start_date, call.end_date) == (date(2026, 12, 15), date(2026, 12, 16))
    assert len(refreshed.bars) == len(first.bars) + 2
    # The refreshed tail is fresh again.
    assert get(service, db, "1h", date(2026, 12, 14), date(2026, 12, 16)).stats.openalgo_calls == 0


def test_daily_tail_refreshes_like_intraday_while_session_runs(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16))
    fake.advance(minutes=3)
    assert get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16)).stats.openalgo_calls == 0
    fake.advance(hours=3)  # 15:03 IST: the session is running, the D bar still changes
    running = get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16))
    assert running.stats.openalgo_calls == 1
    assert fake.history_calls[-1].end_date == date(2026, 12, 16)
    fake.advance(hours=1)  # 16:03 IST, after the 15:30 close plus the grace period
    after = get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16))
    assert after.stats.openalgo_calls == 1
    fake.advance(minutes=30)  # fetched after the close: trusted until the next close
    assert get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16)).stats.openalgo_calls == 0
    fake.advance(hours=6)  # 22:33 IST, still trusted
    assert get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16)).stats.openalgo_calls == 0


def test_cds_tail_uses_the_late_cross_currency_close(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    """A D bar fetched at 18:00 on CDS is not trusted: EURUSD trades until 19:30."""
    fake.now = datetime(2026, 12, 16, 12, 30, tzinfo=UTC)  # 18:00 IST
    get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16), symbol="EURUSD", exchange="CDS")
    fake.advance(minutes=10)
    again = get(
        service, db, "D", date(2026, 12, 1), date(2026, 12, 16), symbol="EURUSD", exchange="CDS"
    )
    assert again.stats.openalgo_calls == 1


def test_crypto_daily_tail_always_uses_short_ttl(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    """CRYPTO never closes and its D candle may be UTC-anchored: no close hint is trusted."""
    fake.now = datetime(2026, 12, 16, 20, 30, tzinfo=UTC)  # 02:00 IST on the 17th
    get(service, db, "D", date(2026, 12, 1), date(2026, 12, 17), symbol="BTCUSD", exchange="CRYPTO")
    fake.advance(minutes=10)
    again = get(
        service, db, "D", date(2026, 12, 1), date(2026, 12, 17), symbol="BTCUSD", exchange="CRYPTO"
    )
    assert again.stats.openalgo_calls == 1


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
    # Fetched newest first.
    assert fake.history_calls[0].end_date == date(2026, 12, 16)
    calls = sorted(fake.history_calls, key=lambda c: c.start_date)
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


def test_series_wide_error_stops_remaining_chunks(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    fake.queue_error("connection_error", "Failed to connect to the server.")
    result = get(service, db, "D", date(2024, 12, 1), date(2026, 12, 16))
    assert result.stats.openalgo_calls == 1
    assert len(fake.history_calls) == 1
    assert result.partial is True


def test_auth_http_error_stops_remaining_chunks(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    fake.queue_error("http_error", "HTTP 403: forbidden", code=403)
    result = get(service, db, "D", date(2024, 12, 1), date(2026, 12, 16))
    assert result.stats.openalgo_calls == 1


def test_range_specific_error_skips_only_that_chunk(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    """A failure tied to one range (here the newest) does not block older chunks."""
    fake.queue_error("http_error", "refusing to persist a partial history with a gap", code=500)
    result = get(service, db, "D", date(2024, 12, 1), date(2026, 12, 16))
    assert result.stats.openalgo_calls == 3
    assert len(result.stats.errors) == 1
    assert result.bars and result.partial is True
    # The failed newest chunk has no coverage, so it is retried next time.
    retry = get(service, db, "D", date(2024, 12, 1), date(2026, 12, 16))
    assert retry.stats.openalgo_calls == 1 and retry.partial is False


def test_oldest_chunk_failing_still_fetches_newer_years(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    calls = 0
    original = fake.history

    def flaky(**kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if kwargs["start_date"] == "2024-12-01":
            return {"status": "error", "message": "gap in history", "error_type": "api_error"}
        return original(**kwargs)

    fake.history = flaky  # type: ignore[method-assign]
    result = get(service, db, "D", date(2024, 12, 1), date(2026, 12, 16))
    assert calls == 3
    first_bar = ist_date(result.bars[0]["time"])
    assert first_bar > date(2025, 11, 1)  # the two newer chunks were stored


def test_fetch_log_carries_request_id(service: OhlcvService, db: Session) -> None:
    get(service, db, "D", date(2024, 12, 1), date(2026, 12, 16), request_id="req-1")
    get(service, db, "D", date(2024, 12, 1), date(2026, 12, 16), request_id="req-2")
    ids = [entry.request_id for entry in db.scalars(select(FetchLog)).all()]
    assert ids == ["req-1"] * 3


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


# Review fixes: broker W and M, partial resampling, interior gaps, adjusted
# history, chunk alignment and request bounds.


def _with_periods(db: Session) -> None:
    """Discovery where the broker itself lists W and M."""
    groups = {**load_fixture("intervals_sample.json")["data"], "weeks": ["W"], "months": ["M"]}
    timeframe_service.apply_discovery(db, groups, SettingsService())


def _last_d_close(service: OhlcvService, db: Session, day: date) -> float:
    daily = get(service, db, "D", day - timedelta(days=10), day)
    return float(daily.bars[-1]["close"])


def test_running_month_keeps_updating_even_if_broker_lists_m(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    """The running M bar is rebuilt from D and never freezes (broker M would)."""
    _with_periods(db)
    fake.now = datetime(2026, 12, 9, 6, 30, tzinfo=UTC)  # Wed 9 Dec
    first = get(service, db, "M", date(2026, 6, 1), date(2026, 12, 9))
    assert first.source == "resampled" and first.last_incomplete is True
    assert {c.interval for c in fake.history_calls} == {"D"}
    assert first.bars[-1]["close"] == _last_d_close(service, db, date(2026, 12, 9))

    fake.now = datetime(2026, 12, 16, 6, 30, tzinfo=UTC)
    mid = get(service, db, "M", date(2026, 6, 1), date(2026, 12, 16))
    assert mid.bars[-1]["close"] == _last_d_close(service, db, date(2026, 12, 16))
    assert mid.last_incomplete is True

    fake.now = datetime(2027, 1, 10, 6, 30, tzinfo=UTC)
    later = get(service, db, "M", date(2026, 6, 1), date(2027, 1, 10))
    december = next(b for b in later.bars if ist_date(b["time"]).month == 12)
    assert december["close"] == _last_d_close(service, db, date(2026, 12, 31))
    assert ist_date(later.bars[-1]["time"]).month == 1 and later.last_incomplete is True


def test_resampled_chunks_are_aligned_to_whole_weeks(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    get(service, db, "W", date(2024, 12, 16), date(2026, 12, 16))
    assert len(fake.history_calls) >= 3
    assert all(call.start_date.weekday() == 0 for call in fake.history_calls)


def test_failed_d_chunk_drops_affected_periods_and_flags_partial(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    """A W built from part of a week's sessions is never served as complete."""
    fake.queue_error("api_error", "gap in history")  # the newest D chunk fails
    partial = get(service, db, "W", date(2024, 12, 16), date(2026, 12, 16))
    assert partial.partial is True
    assert partial.stats.errors
    # Nothing from the failed (newest) chunk is served, not even half a week.
    failed = fake.history_calls[0]
    assert all(ist_date(b["time"]) < failed.start_date for b in partial.bars)
    assert partial.last_incomplete is False

    complete = get(service, db, "W", date(2024, 12, 16), date(2026, 12, 16))
    assert complete.partial is False
    assert len(complete.bars) > len(partial.bars)
    daily = get(service, db, "D", date(2026, 12, 7), date(2026, 12, 11))
    week = next(b for b in complete.bars if ist_date(b["time"]) == date(2026, 12, 7))
    assert week["volume"] == sum(b["volume"] for b in daily.bars)


def test_interior_empty_answer_is_retried_not_final(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    get(service, db, "D", date(2026, 10, 1), date(2026, 10, 31))
    get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16))
    fake.history_queue.append(
        {"status": "error", "message": "No data available", "error_type": "no_data"}
    )
    hole = get(service, db, "D", date(2026, 11, 1), date(2026, 11, 30))
    assert hole.bars == [] and hole.stats.no_data_ranges == 1
    november = [s for s in _spans(db, "D") if s[0] <= date(2026, 11, 15) <= s[1]]
    assert november and november[0][2] is False  # not final

    assert get(service, db, "D", date(2026, 11, 1), date(2026, 11, 30)).stats.openalgo_calls == 0
    fake.advance(hours=25)
    retried = get(service, db, "D", date(2026, 11, 1), date(2026, 11, 30))
    assert retried.stats.openalgo_calls >= 1 and retried.bars


def test_short_interior_gap_and_leading_range_stay_final(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    get(service, db, "D", date(2026, 12, 1), date(2026, 12, 10))
    get(service, db, "D", date(2026, 12, 14), date(2026, 12, 16))
    fake.history_queue.append(
        {"status": "error", "message": "No data available", "error_type": "no_data"}
    )
    get(service, db, "D", date(2026, 12, 11), date(2026, 12, 13))  # 3 days: a weekend
    short = [s for s in _spans(db, "D") if s[0] <= date(2026, 12, 12) <= s[1]]
    assert short and short[0][2] is True

    fake.listed_from = date(2026, 1, 5)
    result = get(service, db, "D", date(2024, 12, 1), date(2026, 12, 16), symbol="NEWCO")
    assert result.stats.no_data_ranges >= 1
    key = SeriesKey("NEWCO", "NSE", "D")
    spans = ohlcv_repo.list_coverage(db, key)
    leading = [c for c in spans if ist_date(c.start_ts) == date(2024, 12, 1)]
    assert leading and leading[0].is_final  # pre-listing: final, never retried


def _halve_prices(fake: FakeOpenAlgo) -> None:
    import pandas as pd

    original = fake.history

    def adjusted(**kwargs: Any) -> Any:
        out = original(**kwargs)
        if isinstance(out, pd.DataFrame):
            out = out.copy()
            for column in ("open", "high", "low", "close"):
                out[column] = out[column] / 2
        return out

    fake.history = adjusted  # type: ignore[method-assign]


def test_adjusted_history_resets_the_instrument_cache(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    """A 1:1 bonus halves past prices; the sentinel overlap notices and refetches."""
    before = get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16))
    get(service, db, "1h", date(2026, 12, 14), date(2026, 12, 16))
    old_close = {b["time"]: b["close"] for b in before.bars}

    fake.advance(days=1)  # Thu 17 Dec: the D tail is stale and gets refetched
    _halve_prices(fake)
    after = get(service, db, "D", date(2026, 12, 1), date(2026, 12, 17))
    assert after.stats.openalgo_calls == 2  # the sentinel refetch, then the full window
    for bar in after.bars:
        if bar["time"] in old_close:
            assert bar["close"] == pytest.approx(old_close[bar["time"]] / 2)
    statuses = [entry.status for entry in db.scalars(select(FetchLog)).all()]
    assert "adjusted" in statuses
    # Every interval of the instrument was dropped, not only D.
    assert ohlcv_repo.list_coverage(db, SeriesKey("RELIANCE", "NSE", "1h")) == []


def test_unchanged_history_does_not_reset(
    service: OhlcvService, db: Session, fake: FakeOpenAlgo
) -> None:
    get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16))
    fake.advance(days=1)
    again = get(service, db, "D", date(2026, 12, 1), date(2026, 12, 17))
    assert again.stats.openalgo_calls == 1
    call = fake.history_calls[-1]
    # The refetch re-asks for the last cached final session as the sentinel.
    assert call.start_date < date(2026, 12, 16)
    statuses = [entry.status for entry in db.scalars(select(FetchLog)).all()]
    assert "adjusted" not in statuses


@pytest.mark.parametrize(
    ("start", "end"),
    [(0, 999_999_999_999), (4_102_444_801, 4_102_444_802), (0, 10**30)],
)
def test_out_of_range_timestamps_are_request_errors(
    service: OhlcvService, db: Session, start: int, end: int
) -> None:
    with pytest.raises(BarsRequestError, match="2100"):
        asyncio.run(service.get_bars(db, "RELIANCE", "NSE", "D", start, end))


def test_existing_broker_w_row_is_served_resampled(service: OhlcvService, db: Session) -> None:
    timeframes_repo.upsert(db, "D", display="D", unit="day", multiplier=1, source="broker")
    timeframes_repo.upsert(db, "W", display="W", unit="week", multiplier=1, source="broker")
    db.commit()
    assert get(service, db, "W", date(2026, 12, 1), date(2026, 12, 16)).source == "resampled"
