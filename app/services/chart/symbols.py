"""Instrument tick sizes for price snapping, cached in the ``symbols`` table.

The tick size comes from OpenAlgo's symbol endpoint through the read-only
gateway (``DataGateway.symbol_info``). A cached row is used until it is
older than ``symbol_ttl_hours``; when OpenAlgo is unreachable or has no
tick size, a stale row is still preferred over the saved default, because
an exchange rarely changes a tick size and a wrong default would snap prices
to the wrong grid.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy.orm import Session

from app.adapters.openalgo.errors import GatewayError
from app.db.models import Symbol
from app.services.chart.chart_settings import ChartTolerances

logger = logging.getLogger(__name__)

Clock = Callable[[], datetime]


class SymbolSource(Protocol):
    async def symbol_info(self, *, symbol: str, exchange: str) -> dict[str, Any]: ...


class SymbolService:
    def __init__(self, gateway: SymbolSource | None, *, clock: Clock | None = None) -> None:
        self._gateway = gateway
        self._clock = clock or (lambda: datetime.now(UTC))

    async def tick_size(
        self, db: Session, symbol: str, exchange: str, settings: ChartTolerances
    ) -> float:
        """The instrument's tick size, or the saved default when none is known."""
        row = db.get(Symbol, (symbol, exchange))
        fresh = row is not None and self._clock() - row.fetched_at < timedelta(
            hours=settings.symbol_ttl_hours
        )
        if row is None or not fresh:
            row = await self._refresh(db, symbol, exchange) or row
        if row is not None and row.tick_size:
            return float(row.tick_size)
        return settings.default_tick_size

    async def _refresh(self, db: Session, symbol: str, exchange: str) -> Symbol | None:
        if self._gateway is None:
            return None
        try:
            info = await self._gateway.symbol_info(symbol=symbol, exchange=exchange)
        except GatewayError as exc:
            logger.info("No symbol info for %s:%s (%s)", exchange, symbol, exc.error_type)
            return None
        row = db.get(Symbol, (symbol, exchange))
        if row is None:
            row = Symbol(symbol=symbol, exchange=exchange)
            db.add(row)
        row.tick_size = info.get("tick_size")
        row.lot_size = info.get("lot_size")
        row.name = info.get("name")
        row.instrument_type = info.get("instrument_type")
        row.fetched_at = self._clock()
        db.commit()
        return row
