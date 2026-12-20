"""A fake openalgo client that behaves like the SDK for intervals(), history() and symbol().

It generates deterministic synthetic bars (weekdays only, with configurable
holidays, never past ``now``), converts them to DataFrames exactly the way
openalgo 2.4.1 does (naive UTC index for D/W/M, IST-aware otherwise), and
records every call. Errors are returned as SDK-style dicts, never raised.
No network, no real key.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.adapters.openalgo.ratelimit import RateLimits

IST = ZoneInfo("Asia/Kolkata")
FIXTURES = Path(__file__).resolve().parent
FAKE_API_KEY = "fake-key-for-tests-only"  # not a real key

# A Wednesday, 12:00 IST: market open on NSE.
DEFAULT_NOW = datetime(2026, 12, 16, 6, 30, tzinfo=UTC)

NO_SLEEP_LIMITS = RateLimits(
    history_spacing=0.0, other_per_second=10_000, backoff_base=0.0, backoff_max=0.0
)


def load_fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def sdk_frame(rows: list[dict[str, Any]], interval: str) -> pd.DataFrame:
    """Mirror of openalgo.data.DataAPI.history's DataFrame conversion."""
    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="s")
    if interval not in ["D", "W", "M"]:
        df["timestamp"] = df["timestamp"].dt.tz_localize("UTC").dt.tz_convert("Asia/Kolkata")
    df = df.set_index("timestamp")
    df = df.sort_index()
    return df[~df.index.duplicated(keep="first")]


def _price(ts: int) -> float:
    return round(1000.0 + (ts // 3600) % 500 * 0.25, 2)


def _bar(ts: int) -> dict[str, Any]:
    base = _price(ts)
    return {
        "timestamp": ts,
        "close": round(base + 0.5, 2),
        "high": round(base + 2.0, 2),
        "low": round(base - 1.0, 2),
        "oi": 0,
        "open": base,
        "volume": 1000 + ts % 101,
    }


def _step(interval: str) -> timedelta:
    number, unit = int(interval[:-1]), interval[-1]
    if unit == "s":
        return timedelta(seconds=number)
    return timedelta(minutes=number * (60 if unit == "h" else 1))


@dataclass
class HistoryCall:
    symbol: str
    exchange: str
    interval: str
    start_date: date
    end_date: date


@dataclass
class FakeOpenAlgo:
    now: datetime = DEFAULT_NOW
    holidays: set[date] = field(default_factory=lambda: {date(2026, 12, 25)})
    listed_from: date = date(2015, 1, 1)
    intervals_data: dict[str, list[str]] = field(
        default_factory=lambda: dict(load_fixture("intervals_sample.json")["data"])
    )
    # Queued answers returned before normal behaviour, e.g. a 429 error dict.
    history_queue: deque[Any] = field(default_factory=deque)
    intervals_queue: deque[Any] = field(default_factory=deque)
    history_calls: list[HistoryCall] = field(default_factory=list)
    intervals_calls: int = 0
    closed: int = 0
    # symbol(): reference data per (symbol, exchange); unknown pairs get the
    # SDK's not-found error dict. Defaults to a 0.05 tick for every symbol.
    symbols: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    default_tick_size: float | None = 0.05
    symbol_queue: deque[Any] = field(default_factory=deque)
    symbol_calls: list[tuple[str, str]] = field(default_factory=list)

    # SDK surface used by the gateway.

    def intervals(self, **kwargs: Any) -> Any:
        self.intervals_calls += 1
        if self.intervals_queue:
            return self.intervals_queue.popleft()
        return {"status": "success", "data": self.intervals_data}

    def history(
        self,
        *,
        symbol: str,
        exchange: str,
        interval: str,
        start_date: str,
        end_date: str,
        source: str = "api",
        **kwargs: Any,
    ) -> Any:
        call = HistoryCall(
            symbol, exchange, interval, date.fromisoformat(start_date), date.fromisoformat(end_date)
        )
        self.history_calls.append(call)
        if self.history_queue:
            return self.history_queue.popleft()
        rows = self.rows_for(call)
        if not rows:
            return {
                "status": "error",
                "message": "No data available for the specified period",
                "error_type": "no_data",
            }
        return sdk_frame(rows, interval)

    def symbol(self, *, symbol: str, exchange: str, **kwargs: Any) -> Any:
        self.symbol_calls.append((symbol, exchange))
        if self.symbol_queue:
            return self.symbol_queue.popleft()
        data = self.symbols.get((symbol, exchange))
        if data is None and self.default_tick_size is not None:
            data = {
                "symbol": symbol,
                "exchange": exchange,
                "name": symbol,
                "lotsize": 1,
                "instrumenttype": "EQ",
                "tick_size": self.default_tick_size,
                "token": "12345",
                "brsymbol": symbol,
            }
        if data is None:
            return {
                "status": "error",
                "message": f"Symbol {symbol} not found in exchange {exchange}",
            }
        return {"status": "success", "data": data}

    def close(self) -> None:
        self.closed += 1

    # Synthetic data.

    def trading_days(self, start: date, end: date) -> list[date]:
        today = self.now.astimezone(IST).date()
        days: list[date] = []
        day = max(start, self.listed_from)
        while day <= min(end, today):
            if day.weekday() < 5 and day not in self.holidays:
                days.append(day)
            day += timedelta(days=1)
        return days

    def rows_for(self, call: HistoryCall) -> list[dict[str, Any]]:
        now_ts = int(self.now.timestamp())
        rows: list[dict[str, Any]] = []
        for day in self.trading_days(call.start_date, call.end_date):
            if call.interval == "D":
                rows.append(_bar(int(datetime.combine(day, time(0, 0), tzinfo=IST).timestamp())))
                continue
            step = _step(call.interval)
            cursor = datetime.combine(day, time(9, 15), tzinfo=IST)
            close = datetime.combine(day, time(15, 30), tzinfo=IST)
            while cursor < close:
                ts = int(cursor.timestamp())
                if ts > now_ts:
                    break
                rows.append(_bar(ts))
                cursor += step
        return rows

    # Helpers for tests.

    def queue_error(self, error_type: str, message: str, code: int | None = None) -> None:
        answer: dict[str, Any] = {"status": "error", "message": message, "error_type": error_type}
        if code is not None:
            answer["code"] = code
        self.history_queue.append(answer)

    def advance(self, **delta: float) -> None:
        self.now = self.now + timedelta(**delta)


@dataclass
class FakeFactory:
    """Stands in for the SDK client class; returns the shared fake and records builds."""

    client: FakeOpenAlgo
    builds: list[str] = field(default_factory=list)  # hosts only, never keys
    key_changes: int = 0
    _last_key: str | None = None

    def __call__(self, *, api_key: str, host: str, timeout: float) -> FakeOpenAlgo:
        self.builds.append(host)
        if self._last_key is not None and api_key != self._last_key:
            self.key_changes += 1
        self._last_key = api_key
        return self.client


def install_fakes(app: Any, fake: FakeOpenAlgo) -> FakeFactory:
    """Preset app.state so on_startup builds the gateway with the fake and no sleeps."""
    factory = FakeFactory(fake)
    app.state.openalgo_client_factory = factory
    app.state.openalgo_rate_limits = NO_SLEEP_LIMITS
    app.state.copilot_clock = lambda: fake.now
    return factory
