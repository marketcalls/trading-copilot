"""Opt-in smoke test against a real local OpenAlgo (pytest -m live).

The key is read ONLY from the COPILOT_LIVE_OPENALGO_KEY environment variable
and the host from COPILOT_LIVE_OPENALGO_HOST (default http://127.0.0.1:5000).
The test is skipped when the key is absent. It calls only intervals() and
history() for RELIANCE on NSE, on D and 1h, and prints the interval groups and
the depth of D history in days. It never prints or stores the key.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta

import pytest

from app.adapters.openalgo.errors import GatewayError
from app.adapters.openalgo.exchanges import ist_date, ist_today
from app.adapters.openalgo.gateway import Credentials, DataGateway

pytestmark = [
    pytest.mark.live,
    # openalgo 2.4.1 calls set_index(inplace=True), which pandas 3 flags.
    pytest.mark.filterwarnings("ignore:The inplace keyword"),
]

SYMBOL, EXCHANGE = "RELIANCE", "NSE"


class _EnvSource:
    def __init__(self, key: str, host: str) -> None:
        self._key = key
        self._host = host

    def load(self) -> Credentials:
        return Credentials(host=self._host, api_key=self._key)

    def mark_used(self) -> None:
        pass


@pytest.fixture(scope="module")
def gateway() -> DataGateway:
    key = os.environ.get("COPILOT_LIVE_OPENALGO_KEY", "").strip()
    if not key:
        pytest.skip("COPILOT_LIVE_OPENALGO_KEY is not set")
    host = os.environ.get("COPILOT_LIVE_OPENALGO_HOST", "http://127.0.0.1:5000").rstrip("/")
    gw = DataGateway(_EnvSource(key, host))
    yield gw  # type: ignore[misc]
    gw.close()


def test_live_intervals(gateway: DataGateway) -> None:
    groups = asyncio.run(gateway.intervals())
    print("\nInterval groups:", {name: codes for name, codes in groups.items()})
    assert "D" in groups["days"]


def test_live_daily_history_depth(gateway: DataGateway) -> None:
    today = ist_today(datetime.now(UTC))
    rows = asyncio.run(
        gateway.history(
            symbol=SYMBOL,
            exchange=EXCHANGE,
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


def test_live_hourly_history(gateway: DataGateway) -> None:
    today = ist_today(datetime.now(UTC))
    try:
        rows = asyncio.run(
            gateway.history(
                symbol=SYMBOL,
                exchange=EXCHANGE,
                interval="1h",
                start_date=today - timedelta(days=10),
                end_date=today,
            )
        )
    except GatewayError as exc:
        pytest.fail(f"1h history failed: {exc.error_type}: {exc.message}")
    print(f"\n1h history: {len(rows)} bars, first at {datetime.fromtimestamp(rows[0]['ts'], UTC)}")
    assert rows
