"""Opt-in smoke test against a real local OpenAlgo (pytest -m live).

Where the key comes from, in order:
1. The key stored in Settings: the app's own settings are loaded (.env and
   COPILOT_* variables, so COPILOT_DATA_DIR picks the data dir), the database
   is opened read-only and the key is decrypted through DbCredentialSource,
   exactly as the app does. The host and the test symbol come from the saved
   preferences too.
2. Fallback: the COPILOT_LIVE_OPENALGO_KEY environment variable, with the
   host from COPILOT_LIVE_OPENALGO_HOST (default http://127.0.0.1:5000) and
   RELIANCE on NSE as the test symbol.

The tests are skipped when neither is available. They call only intervals(),
history() (D, 1h and the 75m base) and symbol() (tick size), and print the
interval groups, the tick size and the depth of D history in days. The key is
only read at runtime: it is never printed, logged or written anywhere, and
nothing is written to the user's database
(the quarterly warm-up check caches into a throwaway SQLite file in the
test's temporary directory).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.openalgo.errors import GatewayError
from app.adapters.openalgo.exchanges import IST, ist_date, ist_today
from app.adapters.openalgo.gateway import (
    Credentials,
    CredentialSource,
    DataGateway,
    DbCredentialSource,
)

pytestmark = [
    pytest.mark.live,
    # openalgo 2.4.1 calls set_index(inplace=True), which pandas 3 flags.
    pytest.mark.filterwarnings("ignore:The inplace keyword"),
]

DEFAULT_SYMBOL = ("RELIANCE", "NSE")


class _EnvSource:
    def __init__(self, key: str, host: str) -> None:
        self._key = key
        self._host = host

    def load(self) -> Credentials:
        return Credentials(host=self._host, api_key=self._key)

    def mark_used(self) -> None:
        pass


class _ReadOnlyDbSource(DbCredentialSource):
    """The app's DB credential path, without the last_used_at write."""

    def mark_used(self) -> None:
        pass


@dataclass(frozen=True)
class LiveTarget:
    gateway: DataGateway
    symbol: str
    exchange: str
    origin: str  # "settings" or "environment", printed for the record


def _settings_source() -> tuple[CredentialSource, tuple[str, str]] | None:
    """DbCredentialSource over the real data dir, or None if no usable key is stored."""
    from app.config import Settings
    from app.core.crypto import DerivedKeys
    from app.services.secrets_service import SecretsService
    from app.services.settings_service import SettingsService

    try:
        settings = Settings()  # type: ignore[call-arg]
    except Exception:  # no .env or invalid keys: nothing stored to use
        return None
    if not settings.db_path.exists():
        return None
    # Read-only: the smoke test must never change the user's database.
    url = f"sqlite:///file:{settings.db_path.as_posix()}?mode=ro&uri=true"
    engine = create_engine(url)
    factory = sessionmaker(engine, expire_on_commit=False)
    keys = DerivedKeys.from_master(settings.encryption_key_bytes, settings.salt_bytes)
    prefs = SettingsService()
    source = _ReadOnlyDbSource(
        factory, SecretsService(keys.secret_box), prefs, upgrade_legacy=False
    )
    try:
        source.load()
        with factory() as db:
            test = prefs.test_symbol(db)
    except GatewayError as exc:
        print(f"\nNo usable key in Settings ({exc.error_type}); trying the environment.")
        engine.dispose()
        return None
    return source, (test.symbol, test.exchange)


@pytest.fixture(scope="module")
def live() -> Iterator[LiveTarget]:
    found = _settings_source()
    if found is not None:
        source, (symbol, exchange) = found
        origin = "settings"
    else:
        key = os.environ.get("COPILOT_LIVE_OPENALGO_KEY", "").strip()
        if not key:
            pytest.skip("no key stored in Settings and COPILOT_LIVE_OPENALGO_KEY is not set")
        host = os.environ.get("COPILOT_LIVE_OPENALGO_HOST", "http://127.0.0.1:5000").rstrip("/")
        source, (symbol, exchange), origin = _EnvSource(key, host), DEFAULT_SYMBOL, "environment"
    gw = DataGateway(source)
    print(f"\nLive key from: {origin}; test symbol {symbol} on {exchange}")
    yield LiveTarget(gw, symbol, exchange, origin)
    gw.close()


def test_live_intervals(live: LiveTarget) -> None:
    groups = asyncio.run(live.gateway.intervals())
    print("\nInterval groups:", groups)
    assert "D" in groups["days"]


def test_live_daily_history_depth(live: LiveTarget) -> None:
    today = ist_today(datetime.now(UTC))
    rows = asyncio.run(
        live.gateway.history(
            symbol=live.symbol,
            exchange=live.exchange,
            interval="D",
            start_date=today - timedelta(days=365 * 25),
            end_date=today,
        )
    )
    first, last = ist_date(rows[0]["ts"]), ist_date(rows[-1]["ts"])
    depth = (last - first).days
    print(f"\nD history: {len(rows)} bars from {first} to {last} ({depth} days)")
    times = [r["ts"] for r in rows]
    assert times == sorted(set(times))


def test_live_hourly_history(live: LiveTarget) -> None:
    today = ist_today(datetime.now(UTC))
    try:
        rows = asyncio.run(
            live.gateway.history(
                symbol=live.symbol,
                exchange=live.exchange,
                interval="1h",
                start_date=today - timedelta(days=10),
                end_date=today,
            )
        )
    except GatewayError as exc:
        pytest.fail(f"1h history failed: {exc.error_type}: {exc.message}")
    print(f"\n1h history: {len(rows)} bars, first at {datetime.fromtimestamp(rows[0]['ts'], UTC)}")
    assert rows


def test_live_75m_session_alignment(live: LiveTarget) -> None:
    """75m bars built from the broker's base start at 09:15, 10:30, 11:45, 13:00, 14:15.

    Uses the same pure pieces as the app (build_plan for the base choice,
    resample_intraday for the session-anchored aggregation) on live base bars,
    so nothing is written to any database.
    """
    from app.services.resample import resample_intraday
    from app.services.timeframe_rules import build_plan, intraday_seconds

    if live.exchange not in ("NSE", "BSE"):
        pytest.skip("the 09:15 to 15:30 alignment check is for NSE or BSE symbols")
    groups = asyncio.run(live.gateway.intervals())
    codes = [code for values in groups.values() for code in values]
    plan = build_plan("75m", codes)
    base_seconds = intraday_seconds(plan.base_code)
    now = datetime.now(UTC)
    today = ist_today(now)
    rows = asyncio.run(
        live.gateway.history(
            symbol=live.symbol,
            exchange=live.exchange,
            interval=plan.base_code,
            start_date=today - timedelta(days=16),
            end_date=today,
        )
    )
    assert rows, "no base bars returned"
    bars = resample_intraday(
        rows,
        seconds=75 * 60,
        base_seconds=base_seconds,
        exchange=live.exchange,
        now_ts=int(now.timestamp()),
    )
    expected = ["09:15", "10:30", "11:45", "13:00", "14:15"]
    per_session: dict[object, list[str]] = {}
    for bar in bars:
        local = datetime.fromtimestamp(bar["ts"], tz=UTC).astimezone(IST)
        per_session.setdefault(local.date(), []).append(local.strftime("%H:%M"))
    # A session is full when its base bars reach the 15:30 close.
    last_base: dict[object, int] = {}
    for row in rows:
        last_base[ist_date(row["ts"])] = row["ts"]
    full = [
        day
        for day, ts in last_base.items()
        if datetime.fromtimestamp(ts + base_seconds, tz=UTC).astimezone(IST).strftime("%H:%M")
        == "15:30"
    ]
    print(f"\n75m from {plan.base_code}: {len(bars)} bars over {len(per_session)} sessions")
    for day in sorted(per_session):
        print(f"  {day}: {' '.join(per_session[day])}")
    assert full, "no full session in the last 16 days"
    for day in full:
        assert per_session[day] == expected, f"{day}: {per_session[day]}"
    # Only the last bar of the latest session may be incomplete.
    assert not any(bar["incomplete"] for bar in bars[:-1])


def test_live_quarterly_warmup_from_a_cold_cache(live: LiveTarget, tmp_path: object) -> None:
    """Q with a long warm-up on an empty cache stays above the history floor.

    Review finding 1: the look-back used to reach 1970 and the request was
    refused for needing more than 60 calls. Now it stops at the floor and the
    short warm-up is reported instead.
    """
    from pathlib import Path

    from app.db.base import Base
    from app.services.ohlcv_service import MAX_CHUNKS_PER_REQUEST, OhlcvService
    from app.services.timeframe_rules import build_plan

    engine = create_engine(f"sqlite:///{Path(str(tmp_path)) / 'live_cache.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    groups = asyncio.run(live.gateway.intervals())
    plan = build_plan("Q", [code for values in groups.values() for code in values])
    now = int(datetime.now(UTC).timestamp())
    service = OhlcvService(live.gateway)
    with factory() as db:
        result = asyncio.run(
            service.preview_custom(db, live.symbol, live.exchange, plan, now, now, warmup_bars=380)
        )
    engine.dispose()
    first = ist_date(result.bars[0]["time"])
    print(
        f"\nQ warm-up: {result.warmup} bars from {first}, "
        f"{result.stats.openalgo_calls} OpenAlgo calls"
    )
    assert 0 < result.stats.openalgo_calls <= MAX_CHUNKS_PER_REQUEST
    assert first.year >= 2000 and 0 < result.warmup < 380


def test_live_symbol_info_tick_size(live: LiveTarget) -> None:
    """The read-only symbol() call gives a positive tick size that prices snap to."""
    info = asyncio.run(live.gateway.symbol_info(symbol=live.symbol, exchange=live.exchange))
    print(f"\nsymbol_info {live.exchange}:{live.symbol}: {info}")
    assert set(info) >= {"tick_size", "lot_size", "name", "instrument_type"}
    tick = info["tick_size"]
    assert tick is not None and 0 < tick < 100, tick
