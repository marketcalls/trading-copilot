"""Chart data feed and the Data check page.

- GET /api/bars?symbol&exchange&interval&from&to returns
  [{time, open, high, low, close, volume, oi}] (the future chart feed) with
  ``X-Cache-Stats``, ``X-Last-Bar-Incomplete`` and ``X-Bars-Partial``
  headers. ``from`` and ``to`` are epoch seconds or YYYY-MM-DD (IST dates,
  inclusive), both optional and capped at 2100-01-01.
- GET /api/coverage?symbol&exchange&interval lists the cached spans.
- GET /api/contracts/current-month?symbol&exchange returns the underlying
  and its current-month contract (app/services/contracts.py), so the
  Workspace shows both for a derivatives instrument.
- GET /data-check is the page; its HTMX form loads GET /data-check/result,
  which shows the last 50 bars, the coverage spans and
  "OpenAlgo calls: n, cache hits: m" for that one request.

These GETs may call OpenAlgo, so CrossSiteFetchGuard (app/core/http_security)
refuses them when a browser marks them as coming from another site or port.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.orm import Session

from app.adapters.openalgo import exchanges
from app.api.deps import get_current_user, get_db, get_settings_service
from app.api.routes.connection import get_ohlcv_service
from app.core.markets import BROKER_INTERVALS, DB_ONLY_INTERVALS, EXCHANGES, interval_display
from app.db.models import OhlcvCoverage, User
from app.db.repositories import ohlcv as ohlcv_repo
from app.db.repositories.ohlcv import SeriesKey
from app.services import timeframe_rules, timeframe_service
from app.services.ohlcv_service import (
    BarsRequestError,
    BarsResult,
    OhlcvService,
    default_range,
    validate_request,
)
from app.services.settings_service import SettingsService
from app.templating import render

router = APIRouter()
logger = logging.getLogger(__name__)

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EPOCH = re.compile(r"^\d{1,12}$")

# Range presets for the Data check form: label and days back from today.
RANGE_PRESETS: tuple[tuple[str, str, int], ...] = (
    ("5d", "5 days", 5),
    ("1mo", "1 month", 30),
    ("3mo", "3 months", 91),
    ("6mo", "6 months", 182),
    ("1y", "1 year", 365),
    ("2y", "2 years", 730),
    ("5y", "5 years", 1826),
)
_PRESET_DAYS = {key: days for key, _label, days in RANGE_PRESETS}
TABLE_ROWS = 50
# Long enough for typed custom codes such as "Quarterly" or "Monthly"; the
# service parses and canonicalises them.
INTERVAL_MAX = 16


def _now(request: Request) -> datetime:
    clock = getattr(request.app.state, "copilot_clock", None)
    return clock() if clock else datetime.now(UTC)


def parse_bound(value: str | None, *, end: bool) -> int | None:
    """Epoch seconds from "1700000000" or an IST date "2024-01-31"."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    if _EPOCH.match(text):
        return int(text)
    if _DATE.match(text):
        try:
            day = date.fromisoformat(text)
            # ist_day_end adds a day: 9999-12-31 overflows datetime here.
            return exchanges.ist_day_end(day) if end else exchanges.ist_day_start(day)
        except (ValueError, OverflowError, OSError) as exc:
            raise BarsRequestError(f"invalid date: {text}") from exc
    raise BarsRequestError("from and to must be epoch seconds or YYYY-MM-DD")


def _resolve_range(
    interval: str, start: str | None, end: str | None, now: datetime
) -> tuple[int, int]:
    from_ts, to_ts = parse_bound(start, end=False), parse_bound(end, end=True)
    default_from, default_to = default_range(interval, now)
    return (default_from if from_ts is None else from_ts, default_to if to_ts is None else to_ts)


def _error(message: str, error_type: str, status_code: int) -> JSONResponse:
    return JSONResponse({"detail": message, "error_type": error_type}, status_code=status_code)


def _stats_headers(result: BarsResult) -> dict[str, str]:
    return {
        "X-Cache-Stats": result.stats.header_value(),
        "X-Bars-Source": result.source,
        "X-Last-Bar-Incomplete": "true" if result.last_incomplete else "false",
        # Part of the range could not be fetched: the bars are correct but
        # some are missing. The client should not treat the series as whole.
        "X-Bars-Partial": "true" if result.partial else "false",
        "Cache-Control": "no-store",
    }


@router.get("/api/bars")
async def api_bars(
    request: Request,
    symbol: str = Query(..., max_length=64),
    exchange: str = Query(..., max_length=16),
    interval: str = Query(..., max_length=INTERVAL_MAX),
    start: str | None = Query(None, alias="from", max_length=16),
    end: str | None = Query(None, alias="to", max_length=16),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: OhlcvService = Depends(get_ohlcv_service),
) -> Response:
    try:
        from_ts, to_ts = _resolve_range(interval, start, end, _now(request))
        result = await service.get_bars(
            db,
            symbol,
            exchange,
            interval,
            from_ts,
            to_ts,
            request_id=getattr(request.state, "request_id", None),
        )
    except BarsRequestError as exc:
        return _error(str(exc), "invalid_request", 400)
    headers = _stats_headers(result)
    if result.stats.errors and not result.bars:
        first = result.stats.errors[0]
        return JSONResponse(
            {"detail": first["message"], "error_type": first["error_type"]},
            status_code=502,
            headers=headers,
        )
    return JSONResponse(result.bars, headers=headers)


@router.get("/api/contracts/current-month")
async def api_current_month(
    request: Request,
    symbol: str = Query(..., max_length=64),
    exchange: str = Query(..., max_length=16),
    user: User = Depends(get_current_user),
) -> Response:
    """``{pair}``: the underlying and current-month contract of a chart symbol.

    ``pair`` is null when no derivatives rule applies (an option, a stock
    exchange without futures). A failed OpenAlgo call is answered with
    ``pair`` null and an ``error`` text, never a 5xx, because the chart
    itself still works without the contract line.
    """
    from app.adapters.openalgo.errors import GatewayError
    from app.services import contracts
    from app.services.market_service import get_market_service

    try:
        symbol = exchanges.normalise_symbol(symbol)
        exchange = exchanges.normalise_exchange(exchange)
    except ValueError as exc:
        return _error(str(exc), "invalid_request", 400)
    if getattr(request.app.state, "gateway", None) is None:
        return JSONResponse({"pair": None, "error": "OpenAlgo is not configured"})
    market = get_market_service(request.app.state)
    try:
        pair = await contracts.resolve_pair(market, symbol, exchange, now=_now(request))
    except (GatewayError, ValueError) as exc:
        message = getattr(exc, "message", None) or str(exc)
        return JSONResponse({"pair": None, "error": message[:200]})
    except Exception as exc:
        # The line is optional: an unexpected failure (an OpenAlgo build
        # without the expiry route, a malformed answer) costs the line only.
        logger.warning(
            "The current-month contract of %s %s failed: %s", symbol, exchange, type(exc).__name__
        )
        return JSONResponse({"pair": None, "error": "the current-month contract is unavailable"})
    return JSONResponse({"pair": pair.to_dict() if pair is not None else None})


def _span_dict(row: OhlcvCoverage) -> dict[str, Any]:
    return {
        "start": row.start_ts,
        "end": row.end_ts,
        "start_date": exchanges.ist_date(row.start_ts).isoformat(),
        "end_date": exchanges.ist_date(row.end_ts).isoformat(),
        "is_final": row.is_final,
        "fetched_at": row.fetched_at.isoformat(),
    }


@router.get("/api/coverage")
def api_coverage(
    symbol: str = Query(..., max_length=64),
    exchange: str = Query(..., max_length=16),
    interval: str = Query(..., max_length=INTERVAL_MAX),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        key, _, _ = validate_request(symbol, exchange, interval, 0, 0)
    except BarsRequestError as exc:
        return _error(str(exc), "invalid_request", 400)
    spans = ohlcv_repo.list_coverage(db, key)
    return JSONResponse(
        {
            "symbol": key.symbol,
            "exchange": key.exchange,
            "interval": key.interval,
            "bar_count": ohlcv_repo.count_bars(db, key),
            "spans": [_span_dict(row) for row in spans],
        }
    )


# Data check page.


def _timeframe_choices(db: Session) -> list[tuple[str, str]]:
    rows = timeframe_service.list_timeframes(db, available_only=True)
    if rows:
        return [(row.code, row.display) for row in rows]
    # Before discovery: offer every interval the history endpoint accepts.
    return [(c, interval_display(c)) for c in BROKER_INTERVALS if c not in DB_ONLY_INTERVALS]


@router.get("/data-check", response_class=HTMLResponse)
def data_check_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings_service: SettingsService = Depends(get_settings_service),
) -> HTMLResponse:
    test = settings_service.test_symbol(db)
    choices = _timeframe_choices(db)
    codes = [code for code, _ in choices]
    return render(
        request,
        "data_check.html",
        {
            "symbol": test.symbol,
            "exchange": test.exchange,
            "exchanges": EXCHANGES,
            "timeframes": choices,
            "selected_tf": "D" if "D" in codes else (codes[0] if codes else "D"),
            "presets": RANGE_PRESETS,
            "selected_preset": "3mo",
        },
        active_nav="data_check",
    )


def _is_intraday_code(interval: str) -> bool:
    """True for bars shorter than a day, broker or custom.

    exchanges.is_intraday only knows broker codes and treats custom codes such
    as 2D as intraday, so custom codes are parsed by the rules module first.
    """
    try:
        return timeframe_rules.parse_timeframe(interval).is_intraday
    except timeframe_rules.TimeframeRuleError:
        return exchanges.is_intraday(interval)


def _bar_label(ts: int, interval: str) -> str:
    local = datetime.fromtimestamp(ts, tz=UTC).astimezone(exchanges.IST)
    if _is_intraday_code(interval):
        return local.strftime("%Y-%m-%d %H:%M:%S" if interval.endswith("s") else "%Y-%m-%d %H:%M")
    return local.date().isoformat()


@router.get("/data-check/result", response_class=HTMLResponse)
async def data_check_result(
    request: Request,
    symbol: str = Query("", max_length=64),
    exchange: str = Query("", max_length=16),
    interval: str = Query("D", max_length=INTERVAL_MAX),
    preset: str = Query("3mo", max_length=8),
    start: str | None = Query(None, alias="from", max_length=16),
    end: str | None = Query(None, alias="to", max_length=16),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: OhlcvService = Depends(get_ohlcv_service),
) -> HTMLResponse:
    now = _now(request)
    request_id = getattr(request.state, "request_id", None)
    context: dict[str, Any] = {"error": None, "result": None}
    try:
        if start or end:
            from_ts, to_ts = _resolve_range(interval, start, end, now)
        else:
            days = _PRESET_DAYS.get(preset)
            if days is None:
                raise BarsRequestError("unknown range preset")
            from_ts, to_ts = default_range(interval, now, days=days)
        result = await service.get_bars(
            db, symbol, exchange, interval, from_ts, to_ts, request_id=request_id
        )
    except BarsRequestError as exc:
        context["error"] = {"error_type": "invalid_request", "message": str(exc)}
        return render(request, "partials/_bars_table.html", context)

    # Coverage of the series actually cached: D for W, M and day-or-longer
    # customs, the intraday base for intraday customs. Custom bars are never
    # stored, so their own key has no coverage rows.
    coverage_key = SeriesKey(
        result.key.symbol, result.key.exchange, result.base_interval or result.key.interval
    )
    newest = list(reversed(result.bars[-TABLE_ROWS:]))
    context.update(
        {
            "result": result,
            "interval_label": interval_display(result.key.interval),
            "rows": [
                {**bar, "label": _bar_label(bar["time"], result.key.interval)} for bar in newest
            ],
            "total_bars": len(result.bars),
            # Counted by the service for exactly this request.
            "openalgo_calls": result.stats.openalgo_calls,
            "partial": result.partial,
            "cache_hits": result.stats.cache_hits,
            "coverage_interval": coverage_key.interval,
            "coverage": [_span_dict(row) for row in ohlcv_repo.list_coverage(db, coverage_key)],
            "range_from": exchanges.ist_date(result.from_ts).isoformat(),
            "range_to": exchanges.ist_date(result.to_ts).isoformat(),
        }
    )
    if result.stats.errors:
        context["error"] = result.stats.errors[0]
    return render(request, "partials/_bars_table.html", context)
