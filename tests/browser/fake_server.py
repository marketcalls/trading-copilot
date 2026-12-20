"""Run the real app on a port with the fake OpenAlgo SDK, for the browser tests.

Started as a subprocess by tests/browser/conftest.py:

    python -m tests.browser.fake_server

Everything comes from the environment the test sets: COPILOT_* app keys
(random per run, never real), COPILOT_DATA_DIR (a temp dir), COPILOT_PORT,
and COPILOT_BROWSER_ADMIN_USER / COPILOT_BROWSER_ADMIN_PASSWORD for the admin
login the test then uses through the real /login form.

Before serving, the database is migrated and seeded: the admin user, a fake
OpenAlgo key (the fake SDK ignores it), timeframe discovery from the fixture
interval list and a custom 75m timeframe. Bars come from ``WavyOpenAlgo``,
a deterministic fake whose prices swing like a real chart so the demo
proposals find pivots and a balance range. Nothing here touches the network.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import UTC, datetime, time
from typing import Any

import uvicorn

from app.config import Settings
from app.core.crypto import DerivedKeys
from app.core.security import PasswordHasher
from app.db import migrations
from app.db.repositories import users as users_repo
from app.db.session import make_engine, make_session_factory
from app.main import create_app
from app.services import timeframe_service
from app.services.secrets_service import OPENALGO_API_KEY, SecretsService
from app.services.settings_service import SettingsService
from tests.fixtures.fake_openalgo import (
    FAKE_API_KEY,
    IST,
    FakeOpenAlgo,
    HistoryCall,
    install_fakes,
    load_fixture,
)

# A Friday after the close (16:00 IST): every bar of the day is final, so the
# screenshots do not depend on a forming bar.
BROWSER_NOW = datetime(2026, 12, 18, 10, 30, tzinfo=UTC)
# The broker has no bars for this symbol on any timeframe.
NO_HISTORY_SYMBOL = "NOHISTORY"


def _mid(ts: int) -> float:
    """A smooth price path: a slow trend, swings of a few weeks and intraday ripples."""
    days = ts / 86400.0
    return (
        2400.0
        + 0.08 * (days - 20000.0)
        + 140.0 * math.sin(days / 23.0)
        + 55.0 * math.sin(days / 6.1 + 1.3)
        + 9.0 * math.sin(ts / 5400.0)
    )


def _round_tick(value: float, tick: float = 0.05) -> float:
    return round(round(value / tick) * tick, 2)


def _wavy_bar(ts: int, seconds: int) -> dict[str, Any]:
    open_ = _mid(ts)
    close = _mid(ts + seconds)
    # Range grows with the bar length so D bars have a believable spread.
    spread = 1.5 + 0.004 * open_ * math.sqrt(seconds / 86400.0)
    wobble = 0.5 + 0.5 * math.sin(ts / 7777.0)
    high = max(open_, close) + spread * (0.4 + wobble)
    low = min(open_, close) - spread * (1.4 - wobble)
    return {
        "timestamp": ts,
        "open": _round_tick(open_),
        "high": _round_tick(high),
        "low": _round_tick(low),
        "close": _round_tick(close),
        "volume": 100_000 + ts % 9973,
        "oi": 0,
    }


@dataclass
class WavyOpenAlgo(FakeOpenAlgo):
    """FakeOpenAlgo with a price path that has real swings."""

    def rows_for(self, call: HistoryCall) -> list[dict[str, Any]]:
        # A valid instrument with no history at all, for the empty-chart state.
        if call.symbol.upper() == NO_HISTORY_SYMBOL:
            return []
        rows = super().rows_for(call)
        if call.interval == "D":
            seconds = 6 * 3600 + 15 * 60
        else:
            number, unit = int(call.interval[:-1]), call.interval[-1]
            seconds = number * (3600 if unit == "h" else 60 if unit == "m" else 1)
        out = []
        for row in rows:
            ts = int(row["timestamp"])
            # D bars are stamped at IST midnight; their prices follow the session.
            anchor = ts + (9 * 3600 + 15 * 60 if call.interval == "D" else 0)
            bar = _wavy_bar(anchor, seconds)
            bar["timestamp"] = ts
            out.append(bar)
        return out


def seed(settings: Settings) -> None:
    """Migrate and seed the temp database the server will use."""
    settings.resolved_data_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_path)
    try:
        migrations.upgrade(engine)
        factory = make_session_factory(engine)
        keys = DerivedKeys.from_master(settings.encryption_key_bytes, settings.salt_bytes)
        hasher = PasswordHasher(settings.pepper_bytes)
        settings_service = SettingsService()
        with factory() as db:
            users_repo.create(
                db,
                os.environ["COPILOT_BROWSER_ADMIN_USER"],
                hasher.hash(os.environ["COPILOT_BROWSER_ADMIN_PASSWORD"]),
            )
            db.commit()
            SecretsService(keys.secret_box).put(db, OPENALGO_API_KEY, FAKE_API_KEY)
            groups = load_fixture("intervals_sample.json")["data"]
            timeframe_service.apply_discovery(db, groups, settings_service)
            timeframe_service.create_custom_timeframe(db, "75m")
            db.commit()
    finally:
        engine.dispose()


def main() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    seed(settings)
    app = create_app(settings)
    fake = WavyOpenAlgo(now=BROWSER_NOW)
    install_fakes(app, fake)
    # The session close of the fake day, for code that asks for "today".
    assert fake.now.astimezone(IST).time() > time(15, 30)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_config=None,
        log_level="warning",
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
