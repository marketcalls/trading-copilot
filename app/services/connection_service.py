"""OpenAlgo connection test and history probe.

The test calls only ``intervals()``; on success it runs timeframe discovery
from the same answer, so no second call is made. The optional probe calls
only ``history()`` for the test symbol on D. Each outcome is stored with its
time in app_settings (``last_connection_check``) for the Settings page. No
result ever contains the API key.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.adapters.openalgo import exchanges
from app.adapters.openalgo.errors import NOT_CONFIGURED, GatewayError
from app.adapters.openalgo.gateway import DataGateway
from app.services import timeframe_service
from app.services.secrets_service import OPENALGO_API_KEY, SecretsService
from app.services.settings_service import SettingsService
from app.services.timeframe_service import DiscoveryResult

logger = logging.getLogger(__name__)

NO_KEY_MESSAGE = "No OpenAlgo API key is saved. Add it under Settings, then run the test again."
PROBE_SESSIONS = 10
# Calendar days to ask for so that 10 sessions fit even around long holidays.
PROBE_LOOKBACK_DAYS = 25

Clock = Callable[[], datetime]


def default_clock() -> datetime:
    return datetime.now(UTC)


@dataclass(slots=True)
class ConnectionResult:
    ok: bool
    checked_at: datetime
    host: str
    error_type: str | None = None
    message: str | None = None
    groups: dict[str, list[str]] = field(default_factory=dict)
    discovery: DiscoveryResult | None = None
    discovery_error: str | None = None


@dataclass(slots=True)
class ProbeBar:
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(slots=True)
class ProbeResult:
    ok: bool
    checked_at: datetime
    symbol: str
    exchange: str
    error_type: str | None = None
    message: str | None = None
    bars: list[ProbeBar] = field(default_factory=list)


async def run_connection_test(
    db: Session,
    gateway: DataGateway,
    settings_service: SettingsService,
    secrets_service: SecretsService,
    *,
    clock: Clock = default_clock,
) -> ConnectionResult:
    """Call intervals(), store the outcome and run discovery on success."""
    host = settings_service.openalgo_host(db)
    checked_at = clock()
    if not secrets_service.has(db, OPENALGO_API_KEY):
        result = ConnectionResult(
            ok=False,
            checked_at=checked_at,
            host=host,
            error_type=NOT_CONFIGURED,
            message=NO_KEY_MESSAGE,
        )
        _record(db, settings_service, result)
        return result

    try:
        groups = await gateway.intervals()
    except GatewayError as exc:
        result = ConnectionResult(
            ok=False,
            checked_at=checked_at,
            host=host,
            error_type=exc.error_type,
            message=_friendly(exc),
        )
        _record(db, settings_service, result)
        return result

    result = ConnectionResult(ok=True, checked_at=checked_at, host=host, groups=groups)
    try:
        result.discovery = timeframe_service.apply_discovery(db, groups, settings_service)
    except Exception as exc:  # a storage problem must not hide a working connection
        db.rollback()
        logger.exception("Timeframe discovery failed after a successful connection test")
        result.discovery_error = f"Timeframe discovery failed: {type(exc).__name__}"
    _record(db, settings_service, result)
    return result


async def history_probe(
    db: Session,
    gateway: DataGateway,
    settings_service: SettingsService,
    secrets_service: SecretsService,
    *,
    clock: Clock = default_clock,
) -> ProbeResult:
    """Fetch the last sessions of the test symbol on D, bypassing the cache.

    The probe goes straight to the gateway on purpose: it checks that the
    broker answers history calls now, which a cache hit would not prove.
    """
    test = settings_service.test_symbol(db)
    checked_at = clock()
    base = ProbeResult(ok=False, checked_at=checked_at, symbol=test.symbol, exchange=test.exchange)
    if not secrets_service.has(db, OPENALGO_API_KEY):
        base.error_type, base.message = NOT_CONFIGURED, NO_KEY_MESSAGE
        return base
    today = exchanges.ist_today(checked_at)
    try:
        rows = await gateway.history(
            symbol=test.symbol,
            exchange=test.exchange,
            interval="D",
            start_date=today - timedelta(days=PROBE_LOOKBACK_DAYS),
            end_date=today,
        )
    except GatewayError as exc:
        base.error_type, base.message = exc.error_type, _friendly(exc)
        return base
    base.ok = True
    base.bars = [
        ProbeBar(
            date=exchanges.ist_date(row["ts"]).isoformat(),
            open=row["open"],
            high=row["high"],
            low=row["low"],
            close=row["close"],
            volume=row["volume"],
        )
        for row in rows[-PROBE_SESSIONS:]
    ]
    return base


def _friendly(exc: GatewayError) -> str:
    """The error message, with a hint for the common first-run failures."""
    hints = {
        "connection_error": "Is OpenAlgo running at the configured host?",
        "timeout_error": "OpenAlgo did not answer in time.",
        "api_error": "Check that the API key is current and the broker session is logged in.",
        # The message already says what to do (log in to OpenAlgo again).
        "broker_session_expired": "",
    }
    hint = hints.get(exc.error_type, "")
    return f"{exc.message} {hint}".strip()


def _record(db: Session, settings_service: SettingsService, result: ConnectionResult) -> None:
    details: dict[str, Any] = {"host": result.host}
    if result.ok:
        details["groups"] = result.groups
    if result.discovery is not None:
        details["discovery"] = result.discovery.to_dict()
    if result.discovery_error:
        details["discovery_error"] = result.discovery_error
    try:
        settings_service.record_connection_check(
            db,
            ok=result.ok,
            checked_at=result.checked_at,
            error_type=result.error_type,
            message=result.message,
            details=details,
        )
    except Exception:
        db.rollback()
        logger.exception("Could not store the connection check result")
