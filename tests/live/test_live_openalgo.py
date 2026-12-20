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

The tests are skipped when neither is available. They call only intervals()
and history() (D and 1h) and print the interval groups and the depth of D
history in days. The key is only read at runtime: it is never printed,
logged or written anywhere, and nothing is written to the database.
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
from app.adapters.openalgo.exchanges import ist_date, ist_today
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
