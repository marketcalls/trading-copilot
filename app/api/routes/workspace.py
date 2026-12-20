"""Chart workspace page (GET /workspace).

The page is a shell: symbol and exchange inputs, the timeframe switcher
(broker, resampled and custom timeframes), the layout switch, the indicator
picker, the chart area, the annotation panel and a chat placeholder. Charts,
annotations and indicators are loaded by the ES modules under
static/js/workspace/ from the JSON chart API, so this route only resolves the
initial symbol, exchange and timeframe.

This router is included by app/api/routes/pages.py, so the route registry
itself does not change.
"""

from __future__ import annotations

import json
import mimetypes
import re
from typing import Final

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db, get_settings_service
from app.core.markets import BROKER_INTERVALS, DB_ONLY_INTERVALS, EXCHANGES, interval_display
from app.db.models import User
from app.services import timeframe_service
from app.services.settings_service import SettingsService
from app.templating import render

# The vendored chart library ships ES modules as .mjs. Windows maps .mjs to
# text/plain in the registry that Python's mimetypes reads, and with
# X-Content-Type-Options: nosniff a browser refuses to run a module served as
# text/plain. Registering the type here (imported once at app start, before
# any request) makes StaticFiles serve it as JavaScript on every platform.
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/javascript", ".js")

router = APIRouter()

# Same symbol alphabet the other pages accept (NSE symbols such as M&M,
# BAJAJ-AUTO, futures and options codes).
SYMBOL_RE: Final = re.compile(r"^[A-Za-z0-9&._\-]{1,64}$")
DEFAULT_TIMEFRAME: Final = "D"


def _timeframe_choices(db: Session) -> list[tuple[str, str]]:
    rows = timeframe_service.list_timeframes(db, available_only=True)
    if rows:
        return [(row.code, row.display) for row in rows]
    # Before discovery: every interval the history endpoint accepts.
    return [(c, interval_display(c)) for c in BROKER_INTERVALS if c not in DB_ONLY_INTERVALS]


@router.get("/workspace", response_class=HTMLResponse)
def workspace_page(
    request: Request,
    symbol: str | None = Query(None, max_length=64),
    exchange: str | None = Query(None, max_length=16),
    tf: str | None = Query(None, max_length=16),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    settings_service: SettingsService = Depends(get_settings_service),
) -> HTMLResponse:
    prefs = settings_service.get_all(db)
    test = prefs.test_symbol
    # Unknown or malformed values fall back to the saved test symbol rather
    # than erroring: the page is a starting point, the inputs fix the rest.
    chosen_symbol = symbol.strip().upper() if symbol and SYMBOL_RE.match(symbol.strip()) else None
    chosen_exchange = exchange.strip().upper() if exchange else None
    if chosen_exchange not in EXCHANGES:
        chosen_exchange = None
    choices = _timeframe_choices(db)
    codes = [code for code, _ in choices]
    tf_explicit = bool(tf and tf in codes)
    if tf_explicit:
        selected_tf = tf
    elif DEFAULT_TIMEFRAME in codes:
        selected_tf = DEFAULT_TIMEFRAME
    else:
        selected_tf = codes[0] if codes else DEFAULT_TIMEFRAME
    stack = [code for code in prefs.default_tf_stack if code]
    return render(
        request,
        "workspace.html",
        {
            "symbol": chosen_symbol or test.symbol,
            "exchange": chosen_exchange or test.exchange,
            "exchanges": EXCHANGES,
            "timeframes": choices,
            "selected_tf": selected_tf,
            "tf_explicit": tf_explicit,
            "stack": stack,
            "stack_labels": [interval_display(code) for code in stack],
            # JSON for data attributes; Jinja escapes the quotes on output.
            "timeframes_json": json.dumps(choices),
            "stack_json": json.dumps(stack),
        },
        active_nav="workspace",
    )
