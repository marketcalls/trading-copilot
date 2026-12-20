"""Indicators pinned to a chart, computed by the SDK and shaped for plotting.

The browser never computes an indicator: values come from
``IndicatorService.compute_indicator`` (openalgo.ta on the same bars as the
chart, any timeframe including custom ones), and this module turns them into
series the page can hand to ``chart.addSeries``. Where a series goes comes
from the catalogue: ``plot`` "overlay" draws on the price pane, "pane" in a
pane of its own; each output's ``style`` picks a line, a histogram or
markers.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import ChartIndicator
from app.services.chart.common import series_identity, timeframe_code
from app.services.chart.errors import ChartValidationError, NotFoundError
from app.services.indicator_catalog import IndicatorCatalog, get_catalog
from app.services.indicator_params import IndicatorError, validate_params

MAX_PER_CHART: Final = 20
# Output style in the catalogue -> series kind on the chart.
KIND_BY_STYLE: Final[dict[str, str]] = {
    "line": "line",
    "histogram": "histogram",
    "markers": "markers",
    "dots": "markers",
    "state": "line",
}


def _catalog(catalog: IndicatorCatalog | None) -> IndicatorCatalog:
    return catalog or get_catalog()


def _to_dict(row: ChartIndicator, catalog: IndicatorCatalog) -> dict[str, Any]:
    spec = catalog.specs.get(row.name)
    return {
        "id": row.id,
        "symbol": row.symbol,
        "exchange": row.exchange,
        "name": row.name,
        "display_name": spec.display_name if spec else row.name,
        "params": dict(row.params or {}),
        "scope_timeframe": row.scope_timeframe,
        "author": row.author,
        "plot": spec.plot if spec else "pane",
        "outputs": [o.to_dict() for o in spec.outputs] if spec else [],
        "available": bool(spec and spec.available),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def _rows(db: Session, user_id: int, symbol: str, exchange: str) -> list[ChartIndicator]:
    stmt = (
        select(ChartIndicator)
        .where(
            ChartIndicator.user_id == user_id,
            ChartIndicator.symbol == symbol,
            ChartIndicator.exchange == exchange,
        )
        .order_by(ChartIndicator.id)
    )
    return list(db.scalars(stmt))


def list_indicators(
    db: Session,
    user_id: int,
    symbol: Any,
    exchange: Any,
    timeframe: Any = None,
    *,
    catalog: IndicatorCatalog | None = None,
) -> list[dict[str, Any]]:
    """Pinned indicators; with ``timeframe``, only those shown on it."""
    sym, ex = series_identity(symbol, exchange)
    tf = timeframe_code(timeframe) if timeframe not in (None, "") else None
    cat = _catalog(catalog)
    return [
        _to_dict(row, cat)
        for row in _rows(db, user_id, sym, ex)
        if tf is None or row.scope_timeframe in (None, tf)
    ]


def add_indicator(
    db: Session,
    user_id: int,
    symbol: Any,
    exchange: Any,
    name: Any,
    params: Any = None,
    *,
    scope_timeframe: Any = None,
    author: str = "human",
    catalog: IndicatorCatalog | None = None,
) -> dict[str, Any]:
    """Pin an indicator after checking its name and parameters against the catalogue."""
    sym, ex = series_identity(symbol, exchange)
    cat = _catalog(catalog)
    if not isinstance(name, str) or not name.strip():
        raise ChartValidationError("name is required")
    if params is not None and not isinstance(params, Mapping):
        raise ChartValidationError("params must be an object")
    if author not in ("human", "agent"):
        raise ChartValidationError("author must be human or agent")
    try:
        spec = cat.get(name.strip().lower())
        validate_params(spec, dict(params or {}), cat.get)
    except IndicatorError as exc:
        raise ChartValidationError(str(exc)) from exc
    if len(_rows(db, user_id, sym, ex)) >= MAX_PER_CHART:
        raise ChartValidationError(f"at most {MAX_PER_CHART} indicators per chart")
    scope = timeframe_code(scope_timeframe) if scope_timeframe not in (None, "") else None
    row = ChartIndicator(
        user_id=user_id,
        symbol=sym,
        exchange=ex,
        name=spec.name,
        # Only what the caller set: SDK defaults stay defaults if they change.
        params=dict(params or {}),
        scope_timeframe=scope,
        author=author,
        created_at=utcnow(),
    )
    db.add(row)
    db.commit()
    return _to_dict(row, cat)


def get_row(db: Session, user_id: int, indicator_id: int) -> ChartIndicator:
    row = db.get(ChartIndicator, indicator_id)
    if row is None or row.user_id != user_id:
        raise NotFoundError("indicator not found")
    return row


def delete_indicator(db: Session, user_id: int, indicator_id: int) -> None:
    db.delete(get_row(db, user_id, indicator_id))
    db.commit()


def _json_value(value: Any) -> float | None:
    if value is None or isinstance(value, str):
        return None
    number = float(value)  # booleans become 1.0 and 0.0 (state outputs)
    return number if math.isfinite(number) else None


def shape_series(
    row: ChartIndicator, result: Mapping[str, Any], catalog: IndicatorCatalog
) -> dict[str, Any]:
    """compute_indicator output as plottable series: [{name, kind, pane, data}]."""
    spec = catalog.specs.get(row.name)
    plot = spec.plot if spec else "pane"
    styles = {o["name"]: o for o in result.get("output_info", [])}
    times = result.get("time", [])
    outputs: list[dict[str, Any]] = []
    for name, values in result.get("outputs", {}).items():
        info = styles.get(name, {})
        kind = KIND_BY_STYLE.get(str(info.get("style", "line")), "line")
        data = []
        for t, v in zip(times, values, strict=False):
            number = _json_value(v)
            if number is None or (kind == "markers" and not number):
                continue  # a gap, or a marker that did not fire
            data.append({"time": int(t), "value": number})
        outputs.append(
            {
                "name": name,
                "label": info.get("label", name),
                "kind": kind,
                "pane": plot,
                "data": data,
            }
        )
    return {
        "id": row.id,
        "name": row.name,
        "plot": plot,
        "params": result.get("params", dict(row.params or {})),
        "timeframe": result.get("timeframe"),
        "outputs": outputs,
        "meta": result.get("meta", {}),
    }


async def indicator_series(
    db: Session,
    user_id: int,
    indicator_id: int,
    service: Any,
    *,
    timeframe: Any = None,
    from_ts: int | None = None,
    to_ts: int | None = None,
    bars: int | None = None,
) -> dict[str, Any]:
    """Compute one pinned indicator on ``timeframe`` (default: its scope)."""
    row = get_row(db, user_id, indicator_id)
    chosen = timeframe if timeframe not in (None, "") else row.scope_timeframe
    if chosen is None:
        raise ChartValidationError("timeframe is required for an indicator without a scope")
    tf = timeframe_code(chosen)
    if row.scope_timeframe is not None and tf != row.scope_timeframe:
        raise ChartValidationError(f"this indicator is pinned to {row.scope_timeframe}, not {tf}")
    result = await service.compute_indicator(
        db,
        row.symbol,
        row.exchange,
        tf,
        row.name,
        dict(row.params or {}),
        from_ts,
        to_ts,
        bars,
    )
    return shape_series(row, result, service.catalog)
