"""Custom timeframes end to end: service, cache and the builder routes.

Real SQLite schema, real DataGateway, fake SDK client (no network).
"""

from __future__ import annotations

import asyncio
import itertools
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy.orm import Session

from app.adapters.openalgo.exchanges import IST, ist_date, ist_day_end, ist_day_start
from app.adapters.openalgo.gateway import Credentials, DataGateway
from app.adapters.openalgo.ratelimit import RateLimiter
from app.config import Settings
from app.db.repositories import timeframes as timeframes_repo
from app.main import create_app
from app.services import timeframe_service
from app.services.ohlcv_service import BarsRequestError, BarsResult, OhlcvService
from app.services.secrets_service import OPENALGO_API_KEY
from app.services.settings_service import SettingsService
from app.services.timeframe_rules import TimeframeRuleError
from tests.conftest import LoggedIn
from tests.fixtures.fake_openalgo import (
    FAKE_API_KEY,
    NO_SLEEP_LIMITS,
    FakeFactory,
    FakeOpenAlgo,
    install_fakes,
    load_fixture,
)

# Wed 16 Dec 2026, 12:00 IST: NSE is open.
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


@pytest.fixture
def discovered(db: Session) -> Session:
    timeframe_service.apply_discovery(
        db, load_fixture("intervals_sample.json")["data"], SettingsService()
    )
    return db


def get(
    service: OhlcvService,
    db: Session,
    interval: str,
    start: date,
    end: date,
    **kwargs: Any,
) -> BarsResult:
    return asyncio.run(
        service.get_bars(
            db, "RELIANCE", "NSE", interval, ist_day_start(start), ist_day_end(end), **kwargs
        )
    )


def hm(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=IST).strftime("%H:%M")


# Service layer.


def test_create_lists_and_orders_custom_timeframes(discovered: Session) -> None:
    db = discovered
    row = timeframe_service.create_custom_timeframe(db, "75m")
    assert (row.source, row.base_code, row.session_anchor) == ("custom", "15m", "session_open")
    assert row.rule_json["seconds"] == 4500 and row.unit == "minute" and row.multiplier == 75
    timeframe_service.create_custom_timeframe(db, "Quarterly")
    timeframe_service.create_custom_timeframe(db, "2d")

    codes = [r.code for r in timeframe_service.list_timeframes(db)]
    assert codes.index("1h") < codes.index("75m") < codes.index("D") < codes.index("2D")
    assert codes.index("M") < codes.index("Q")
    custom = timeframe_service.list_timeframes(db, source="custom")
    assert [r.code for r in custom] == ["75m", "2D", "Q"]
    assert timeframe_service.get_custom_timeframe(db, "75M") is None  # 75M is months
    assert timeframe_service.get_custom_timeframe(db, "3M") is not None  # same as Q


def test_create_rejects_duplicates_and_bad_codes(discovered: Session) -> None:
    db = discovered
    timeframe_service.create_custom_timeframe(db, "2H")
    with pytest.raises(timeframe_service.TimeframeExistsError, match="already a custom"):
        timeframe_service.create_custom_timeframe(db, "120m")
    with pytest.raises(timeframe_service.TimeframeExistsError, match="broker"):
        timeframe_service.create_custom_timeframe(db, "60m")
    with pytest.raises(timeframe_service.TimeframeExistsError, match="resampled"):
        timeframe_service.create_custom_timeframe(db, "1W")
    with pytest.raises(TimeframeRuleError, match="unknown unit"):
        timeframe_service.create_custom_timeframe(db, "5x")


def test_create_needs_discovery_first(db: Session) -> None:
    with pytest.raises(TimeframeRuleError, match="Rediscover"):
        timeframe_service.create_custom_timeframe(db, "75m")


def test_delete_only_custom_rows(discovered: Session) -> None:
    db = discovered
    timeframe_service.create_custom_timeframe(db, "2W")
    assert timeframe_service.delete_custom_timeframe(db, "2w") == "2W"
    assert timeframes_repo.get_by_code(db, "2W") is None
    with pytest.raises(timeframe_service.TimeframeNotFoundError):
        timeframe_service.delete_custom_timeframe(db, "2W")
    with pytest.raises(TimeframeRuleError, match="cannot be deleted"):
        timeframe_service.delete_custom_timeframe(db, "D")


def test_discovery_keeps_custom_rows_and_tracks_their_base(discovered: Session) -> None:
    db = discovered
    timeframe_service.create_custom_timeframe(db, "75m")
    groups = dict(load_fixture("intervals_sample.json")["data"])
    groups["minutes"] = ["1m", "5m"]  # 15m (and 30m) disappear
    timeframe_service.apply_discovery(db, groups, SettingsService())
    row = timeframes_repo.get_by_code(db, "75m")
    assert row is not None and row.source == "custom" and not row.available
    timeframe_service.apply_discovery(
        db, load_fixture("intervals_sample.json")["data"], SettingsService()
    )
    row = timeframes_repo.get_by_code(db, "75m")
    assert row is not None and row.available


def test_75m_bars_from_cached_15m(
    service: OhlcvService, discovered: Session, fake: FakeOpenAlgo
) -> None:
    db = discovered
    timeframe_service.create_custom_timeframe(db, "75m")
    result = get(service, db, "75m", date(2026, 12, 14), date(2026, 12, 16))
    assert result.source == "custom" and result.base_interval == "15m"
    assert {c.interval for c in fake.history_calls} == {"15m"}
    per_day = Counter(ist_date(b["time"]) for b in result.bars)
    assert per_day[date(2026, 12, 14)] == 5 and per_day[date(2026, 12, 15)] == 5
    monday = [hm(b["time"]) for b in result.bars if ist_date(b["time"]) == date(2026, 12, 14)]
    assert monday == ["09:15", "10:30", "11:45", "13:00", "14:15"]
    assert set(result.bars[0]) == {
        "time",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "oi",
        "incomplete",
        "session_truncated",
    }
    # Today (Wednesday) is running at 12:00: 09:15, 10:30 and 11:45 so far.
    today = [b for b in result.bars if ist_date(b["time"]) == date(2026, 12, 16)]
    assert [hm(b["time"]) for b in today] == ["09:15", "10:30", "11:45"]
    assert [b["incomplete"] for b in today] == [False, False, True]
    assert result.last_incomplete is True
    assert not any(b["incomplete"] for b in result.bars[:-1])

    # The bars are the aggregate of the cached 15m bars.
    base = get(service, db, "15m", date(2026, 12, 14), date(2026, 12, 14))
    first = result.bars[0]
    group = base.bars[:5]
    assert first["open"] == group[0]["open"] and first["close"] == group[-1]["close"]
    assert first["high"] == max(b["high"] for b in group)
    assert first["volume"] == sum(b["volume"] for b in group)
    assert base.stats.openalgo_calls == 0  # shared base cache

    again = get(service, db, "75m", date(2026, 12, 14), date(2026, 12, 15))
    assert again.stats.openalgo_calls == 0


def test_2h_alias_and_session_truncation(service: OhlcvService, discovered: Session) -> None:
    db = discovered
    timeframe_service.create_custom_timeframe(db, "2H")
    result = get(service, db, "120m", date(2026, 12, 14), date(2026, 12, 14))
    assert result.key.interval == "2h" and result.base_interval == "1h"
    assert [hm(b["time"]) for b in result.bars] == ["09:15", "11:15", "13:15", "15:15"]
    assert [b["session_truncated"] for b in result.bars] == [False, False, False, True]
    assert not any(b["incomplete"] for b in result.bars)


def test_requested_range_is_respected_within_a_day(
    service: OhlcvService, discovered: Session
) -> None:
    db = discovered
    timeframe_service.create_custom_timeframe(db, "75m")
    start = int(datetime(2026, 12, 14, 10, 0, tzinfo=IST).timestamp())
    end = int(datetime(2026, 12, 14, 13, 0, tzinfo=IST).timestamp())
    result = asyncio.run(service.get_bars(db, "RELIANCE", "NSE", "75m", start, end))
    assert [hm(b["time"]) for b in result.bars] == ["10:30", "11:45", "13:00"]


def test_day_multiples_use_the_d_path(
    service: OhlcvService, discovered: Session, fake: FakeOpenAlgo
) -> None:
    db = discovered
    for code in ("2D", "2W", "Q"):
        timeframe_service.create_custom_timeframe(db, code)
    two_day = get(service, db, "2D", date(2026, 11, 2), date(2026, 12, 16))
    assert two_day.source == "custom" and two_day.base_interval == "D"
    assert {c.interval for c in fake.history_calls} == {"D"}
    assert all(b["session_truncated"] is False for b in two_day.bars)
    assert two_day.bars[-1]["incomplete"] is True and two_day.last_incomplete

    # The window widens to the start of the pair holding 2 Nov.
    daily = get(service, db, "D", ist_date(two_day.from_ts), date(2026, 12, 16))
    assert daily.stats.openalgo_calls == 0
    assert sum(b["volume"] for b in two_day.bars) == sum(
        b["volume"] for b in daily.bars if b["time"] >= two_day.bars[0]["time"]
    )

    quarter = get(service, db, "Q", date(2026, 1, 15), date(2026, 12, 16))
    assert [ist_date(b["time"]) for b in quarter.bars] == [
        date(2026, 1, 1),
        date(2026, 4, 1),
        date(2026, 7, 1),
        date(2026, 10, 1),
    ]
    assert [b["incomplete"] for b in quarter.bars] == [False, False, False, True]

    fortnight = get(service, db, "2W", date(2026, 10, 1), date(2026, 12, 16))
    stamps = [ist_date(b["time"]) for b in fortnight.bars]
    assert all((b - a).days == 14 for a, b in itertools.pairwise(stamps))


def test_failed_base_chunk_flags_partial(
    service: OhlcvService, discovered: Session, fake: FakeOpenAlgo
) -> None:
    db = discovered
    timeframe_service.create_custom_timeframe(db, "2W")
    fake.queue_error("api_error", "gap in history")  # the newest D chunk fails
    result = get(service, db, "2W", date(2024, 12, 16), date(2026, 12, 16))
    assert result.partial and result.stats.errors
    failed = fake.history_calls[0]
    assert all(ist_date(b["time"]) < failed.start_date for b in result.bars)


def test_warmup_bars_before_the_window(service: OhlcvService, discovered: Session) -> None:
    db = discovered
    timeframe_service.create_custom_timeframe(db, "75m")
    plain = get(service, db, "75m", date(2026, 12, 15), date(2026, 12, 16))
    warm = get(service, db, "75m", date(2026, 12, 15), date(2026, 12, 16), warmup_bars=12)
    assert warm.warmup == 12
    assert warm.bars[12:] == plain.bars
    assert all(b["time"] < plain.bars[0]["time"] for b in warm.bars[:12])

    daily = get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16), warmup_bars=30)
    assert daily.warmup == 30 and daily.from_ts == ist_day_start(date(2026, 12, 1))
    weekly = get(service, db, "W", date(2026, 12, 1), date(2026, 12, 16), warmup_bars=5)
    assert weekly.warmup == 5
    with pytest.raises(BarsRequestError, match="warmup_bars"):
        get(service, db, "D", date(2026, 12, 1), date(2026, 12, 16), warmup_bars=-1)


def test_unavailable_or_unknown_custom_codes(service: OhlcvService, discovered: Session) -> None:
    db = discovered
    with pytest.raises(BarsRequestError, match="interval must be one of"):
        get(service, db, "75m", date(2026, 12, 14), date(2026, 12, 16))
    timeframe_service.create_custom_timeframe(db, "75m")
    base = timeframes_repo.get_by_code(db, "15m")
    assert base is not None
    base.available = False
    db.commit()
    with pytest.raises(BarsRequestError, match="15m"):
        get(service, db, "75m", date(2026, 12, 14), date(2026, 12, 16))


def test_preview_builds_an_unsaved_plan(service: OhlcvService, discovered: Session) -> None:
    db = discovered
    plan = timeframe_service.plan_custom(db, "25m")
    result = asyncio.run(
        service.preview_custom(
            db,
            "RELIANCE",
            "NSE",
            plan,
            ist_day_start(date(2026, 12, 14)),
            ist_day_end(date(2026, 12, 14)),
        )
    )
    assert result.base_interval == "5m"
    assert len(result.bars) == 15  # 375 minutes / 25
    assert timeframes_repo.get_by_code(db, "25m") is None


# HTTP layer.


@pytest.fixture
def app(settings: Settings, db_path: object, fake: FakeOpenAlgo) -> FastAPI:
    application = create_app(settings)
    install_fakes(application, fake)
    return application


@pytest.fixture
def admin(admin_client: LoggedIn) -> LoggedIn:
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        app.state.secrets_service.put(db, OPENALGO_API_KEY, FAKE_API_KEY)
    headers = {"X-CSRF-Token": admin_client.csrf, "Accept": "application/json"}
    assert admin_client.client.post("/timeframes/rediscover", headers=headers).status_code == 200
    return admin_client


def _json(admin: LoggedIn) -> dict[str, str]:
    return {"X-CSRF-Token": admin.csrf, "Accept": "application/json"}


def test_page_shows_builder_and_validates_live(admin: LoggedIn) -> None:
    client = admin.client
    page = client.get("/timeframes").text
    assert 'data-testid="tf-builder"' in page and 'hx-get="/timeframes/custom/validate"' in page
    assert "None yet" in page

    fragment = client.get("/timeframes/custom/validate", params={"code": "75m"}).text
    assert "15m" in fragment and "x 5" in fragment and "valid" in fragment
    bad = client.get("/timeframes/custom/validate", params={"code": "7x"}).text
    assert "unknown unit" in bad
    exists = client.get("/timeframes/custom/validate", params={"code": "60m"}).text
    assert "already exists as a broker timeframe" in exists

    info = client.get("/timeframes/custom/validate?code=2D&format=json").json()
    assert info["ok"] and info["code"] == "2D" and info["base_code"] == "D"
    assert info["session_anchor"].startswith("epoch:")


def test_create_with_form_then_it_appears_everywhere(admin: LoggedIn) -> None:
    client = admin.client
    response = client.post("/timeframes/custom", data={"code": "75m", "csrf_token": admin.csrf})
    assert response.status_code == 303 and response.headers["location"] == "/timeframes"
    page = client.get("/timeframes").text
    assert "Custom timeframe 75m saved, built from 15m." in page
    assert 'action="/timeframes/custom/75m/delete"' in page

    data = client.get("/timeframes?format=json").json()
    row = next(r for r in data["timeframes"] if r["code"] == "75m")
    assert row["source"] == "custom" and row["base_code"] == "15m"
    assert "session" in row["description"]

    data_check = client.get("/data-check").text
    assert '<option value="75m"' in data_check


def test_create_json_errors_and_csrf(admin: LoggedIn) -> None:
    client = admin.client
    created = client.post("/timeframes/custom", json={"code": "2W"}, headers=_json(admin))
    assert created.status_code == 201
    assert created.json()["timeframe"]["code"] == "2W"
    duplicate = client.post("/timeframes/custom", json={"code": "2w"}, headers=_json(admin))
    assert duplicate.status_code == 409 and duplicate.json()["error_type"] == "exists"
    invalid = client.post("/timeframes/custom", json={"code": "7s"}, headers=_json(admin))
    assert invalid.status_code == 400 and "divides" in invalid.json()["detail"]
    no_csrf = client.post("/timeframes/custom", json={"code": "3D"})
    assert no_csrf.status_code == 403


def test_preview_fragment_and_json(admin: LoggedIn, fake: FakeOpenAlgo) -> None:
    client = admin.client
    html = client.post(
        "/timeframes/custom/preview",
        data={"code": "2H", "symbol": "RELIANCE", "exchange": "NSE"},
        headers={"X-CSRF-Token": admin.csrf},
    ).text
    assert 'data-testid="tf-preview"' in html and "truncated" in html and "incomplete" in html
    data = client.post(
        "/timeframes/custom/preview", json={"code": "75m"}, headers=_json(admin)
    ).json()
    assert data["ok"] and data["base_code"] == "15m" and data["bars"]
    assert data["bars"][-1]["incomplete"] is True
    bad = client.post("/timeframes/custom/preview", json={"code": "7x"}, headers=_json(admin))
    assert bad.status_code == 400
    listed = client.get("/timeframes?format=json").json()["timeframes"]
    assert not any(r["source"] == "custom" for r in listed)


def test_api_bars_serves_custom_timeframes(admin: LoggedIn) -> None:
    client = admin.client
    client.post("/timeframes/custom", json={"code": "75m"}, headers=_json(admin))
    response = client.get(
        "/api/bars",
        params={
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "interval": "75m",
            "from": "2026-12-14",
            "to": "2026-12-16",
        },
    )
    assert response.status_code == 200
    assert response.headers["x-bars-source"] == "custom"
    assert response.headers["x-last-bar-incomplete"] == "true"
    bars = response.json()
    assert len(bars) == 13 and bars[-1]["incomplete"] is True


def test_delete_with_form_and_json(admin: LoggedIn) -> None:
    client = admin.client
    client.post("/timeframes/custom", json={"code": "3D"}, headers=_json(admin))
    client.post("/timeframes/custom", json={"code": "Q"}, headers=_json(admin))
    response = client.post("/timeframes/custom/3D/delete", data={"csrf_token": admin.csrf})
    assert response.status_code == 303
    assert "Custom timeframe 3D deleted." in client.get("/timeframes").text
    deleted = client.post("/timeframes/custom/Q/delete", headers=_json(admin))
    assert deleted.json() == {"ok": True, "deleted": "Q"}
    missing = client.post("/timeframes/custom/Q/delete", headers=_json(admin))
    assert missing.status_code == 404
    broker = client.post("/timeframes/custom/D/delete", headers=_json(admin))
    assert broker.status_code == 400
    no_csrf = client.post("/timeframes/custom/D/delete")
    assert no_csrf.status_code == 403


def test_default_range_for_custom_codes() -> None:
    from app.services.ohlcv_service import default_range

    now = NOW
    start, end = default_range("Q", now)
    assert (end - start) > 9 * 365 * 86_400
    start, end = default_range("75m", now)  # an hour or longer: a month of sessions
    assert timedelta(days=30) < timedelta(seconds=end - start) < timedelta(days=32)
    start, end = default_range("25m", now)
    assert timedelta(seconds=end - start) < timedelta(days=12)
    assert default_range("1h", now) == default_range("15m", now)  # broker codes unchanged


def test_data_check_shows_base_coverage_and_day_labels(admin: LoggedIn) -> None:
    client = admin.client
    for code in ("75m", "2D"):
        client.post("/timeframes/custom", json={"code": code}, headers=_json(admin))
    params = {"symbol": "RELIANCE", "exchange": "NSE", "from": "2026-12-14", "to": "2026-12-16"}
    intraday = client.get("/data-check/result", params={**params, "interval": "75m"}).text
    # Custom bars are never stored: the coverage panel shows the 15m base.
    assert "built from 15m" in intraday
    assert "09:15" in intraday and "10:30" in intraday
    assert "Coverage (15m)" in intraday and "0 spans" not in intraday

    daily = client.get(
        "/data-check/result", params={**params, "interval": "2D", "from": "2026-11-01"}
    ).text
    assert "built from D" in daily
    # Day-or-longer custom bars are labelled with a date only.
    assert " 00:00<" not in daily and "2026-12-" in daily

    # Typed words longer than 8 characters resolve like canonical codes.
    client.post("/timeframes/custom", json={"code": "Q"}, headers=_json(admin))
    word = client.get("/api/bars", params={**params, "interval": "Quarterly"})
    assert word.status_code == 200 and word.headers["x-bars-source"] == "custom"


def test_indicator_on_custom_timeframe_through_the_real_cache(
    admin: LoggedIn, fake: FakeOpenAlgo
) -> None:
    client = admin.client
    client.post("/timeframes/custom", json={"code": "75m"}, headers=_json(admin))
    body = {
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "timeframe": "75m",
        "name": "supertrend",
        "params": {"period": 10, "multiplier": 3},
        "bars": 15,
    }
    first = client.post("/indicators/compute", json=body, headers=_json(admin))
    assert first.status_code == 200, first.text
    data = first.json()
    assert data["meta"]["source"] == "custom" and data["meta"]["base"] == "15m"
    assert len(data["time"]) == 15
    starts = {hm(t) for t in data["time"]}
    assert starts <= {"09:15", "10:30", "11:45", "13:00", "14:15"}
    assert data["meta"]["warmup_satisfied"] is True
    for values in data["outputs"].values():
        assert len(values) == 15 and all(v is not None for v in values)
    # The same request again is served from the cached 15m base.
    calls = len(fake.history_calls)
    again = client.post("/indicators/compute", json=body, headers=_json(admin)).json()
    assert again["outputs"] == data["outputs"]
    assert len(fake.history_calls) == calls


# Review findings 1 and 18: warm-up look-back floor and chunk budget.


def test_cold_cache_quarterly_warmup_stops_at_the_history_floor(
    service: OhlcvService, discovered: Session, fake: FakeOpenAlgo
) -> None:
    db = discovered
    fake.listed_from = date(2001, 1, 1)
    timeframe_service.create_custom_timeframe(db, "Q")
    timeframe_service.create_custom_timeframe(db, "Y")
    # IndicatorService asks for DEFAULT_BARS + warm-up bars before "now".
    result = get(service, db, "Q", date(2026, 12, 16), date(2026, 12, 16), warmup_bars=380)
    starts = [call.start_date for call in fake.history_calls]
    assert min(starts) >= date(2000, 1, 1)
    assert result.stats.openalgo_calls == len(fake.history_calls) <= 30
    assert 0 < result.warmup < 380  # flagged short, not refused
    assert ist_date(result.bars[0]["time"]) >= date(2001, 1, 1)
    calls = len(fake.history_calls)
    yearly = get(service, db, "Y", date(2026, 12, 16), date(2026, 12, 16), warmup_bars=35)
    assert yearly.stats.openalgo_calls == 0 and len(fake.history_calls) == calls  # D is cached
    assert yearly.warmup == 25  # 2001..2025


def test_warmup_that_needs_too_many_calls_is_shortened(
    fake: FakeOpenAlgo, discovered: Session
) -> None:
    db = discovered
    gateway = DataGateway(
        _Source(), limiter=RateLimiter(NO_SLEEP_LIMITS), client_factory=FakeFactory(fake)
    )
    # A floor at 1970 makes the full look-back need more than 60 D calls.
    service = OhlcvService(gateway, clock=lambda: fake.now, history_floor=date(1970, 1, 2))
    timeframe_service.create_custom_timeframe(db, "Q")
    result = get(service, db, "Q", date(2026, 12, 16), date(2026, 12, 16), warmup_bars=380)
    assert 0 < len(fake.history_calls) <= 60
    assert result.warmup > 0 and result.bars[-1]["time"] >= ist_day_start(date(2026, 10, 1))


def test_window_too_long_is_still_refused(service: OhlcvService, discovered: Session) -> None:
    with pytest.raises(BarsRequestError, match="OpenAlgo calls"):
        get(service, discovered, "1h", date(2020, 1, 1), date(2026, 12, 16), warmup_bars=5)


# Review finding 17: broker bars report a forming last bar too.


def test_broker_last_bar_incomplete_follows_the_clock(
    service: OhlcvService, discovered: Session, fake: FakeOpenAlgo
) -> None:
    db = discovered
    today, yesterday = date(2026, 12, 16), date(2026, 12, 15)
    assert get(service, db, "15m", today, today).last_incomplete  # 12:00 bar forming
    assert get(service, db, "D", today, today).last_incomplete  # session running
    assert not get(service, db, "15m", yesterday, yesterday).last_incomplete
    assert not get(service, db, "D", yesterday, yesterday).last_incomplete
    fake.advance(hours=4)  # 16:00 IST: the tails are refetched after the close
    assert not get(service, db, "15m", today, today).last_incomplete
    assert not get(service, db, "D", today, today).last_incomplete


# Review finding 6: a custom bar built from a tail fetched before the close.


def test_custom_tail_fetched_before_the_close_stays_incomplete(
    service: OhlcvService, discovered: Session, fake: FakeOpenAlgo
) -> None:
    db = discovered
    timeframe_service.create_custom_timeframe(db, "75m")
    today = date(2026, 12, 16)
    fake.advance(hours=3, minutes=28)  # 15:28 IST: the 15:15 bar is still forming
    assert get(service, db, "75m", today, today).bars[-1]["incomplete"]
    fake.advance(minutes=3)  # 15:31: cache not stale yet, data from 15:28
    late = get(service, db, "75m", today, today)
    assert late.stats.openalgo_calls == 0
    assert hm(late.bars[-1]["time"]) == "14:15" and late.bars[-1]["incomplete"]
    assert late.last_incomplete
    fake.advance(minutes=3)  # 15:34: the tail is refetched after the close
    settled = get(service, db, "75m", today, today)
    assert settled.stats.openalgo_calls == 1 and not settled.bars[-1]["incomplete"]


def test_too_long_input_reports_the_limit_it_enforces(discovered: Session) -> None:
    # Review finding 20: the message named the 16-character code limit while
    # the check is on the 32-character input.
    from app.api.routes.timeframes import MAX_INPUT_LENGTH, describe_code

    info = describe_code(discovered, "7" * (MAX_INPUT_LENGTH + 1))
    assert info["error"] == f"a timeframe code is at most {MAX_INPUT_LENGTH} characters"
    assert describe_code(discovered, "2           weeks")["ok"]


def test_indicator_meta_flags_a_forming_broker_bar(
    service: OhlcvService, discovered: Session
) -> None:
    # Review finding 17: incomplete_last_bar is set for broker timeframes too.
    from app.services.indicator_service import IndicatorService

    indicators = IndicatorService(service)
    live = asyncio.run(
        indicators.compute_indicator(discovered, "RELIANCE", "NSE", "15m", "rsi", {}, bars=5)
    )
    assert live["meta"]["incomplete_last_bar"] is True
    past_to = ist_day_end(date(2026, 12, 15))
    past = asyncio.run(
        indicators.compute_indicator(
            discovered, "RELIANCE", "NSE", "15m", "rsi", {}, to_ts=past_to, bars=5
        )
    )
    assert past["meta"]["incomplete_last_bar"] is False
