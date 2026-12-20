"""Render specs for tables, charts and dashboards, filled from stored tool results.

The model never types a number into a block. A spec names a stored tool
result (``tr_3``), a path inside it and the columns or series to show; this
module checks every reference against the store and copies the values
across. A reference that does not resolve is a :class:`BlockSpecError`
whose hints list what does exist (result ids, keys at the failing level,
row fields), so the model can fix its spec in the same turn.

Paths are dotted keys with optional list indices: ``zones``,
``per_timeframe.0``, ``summary.last_close``, ``bars.-1.close``. An empty
path means the whole result.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agents.results import StoredResult, ToolResultStore
from app.services.chart.geometry import time_label

MAX_TABLE_ROWS: Final = 200
MAX_COLUMNS: Final = 12
MAX_TILES: Final = 12
MAX_DASHBOARD_TABLES: Final = 3
MAX_DASHBOARD_CHARTS: Final = 2
MAX_CHART_BARS: Final = 1500
MAX_CHART_INDICATORS: Final = 6
MAX_TITLE: Final = 120
# Epoch seconds between 2000-01-01 and 2100-01-01: read as a time in "auto".
_EPOCH_MIN: Final = 946_684_800
_EPOCH_MAX: Final = 4_102_444_800
_TIME_KEYS: Final = ("time", "start_time", "end_time", "from", "to", "fetched_at")

Format = Literal["auto", "price", "number", "integer", "percent", "time", "text"]
AnnotationScope = Literal["none", "this_turn", "chart"]


class BlockSpecError(ValueError):
    """A spec that does not resolve against the stored results."""

    def __init__(self, message: str, *, hints: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hints = hints or {}


# Specs (also the tool parameter types, so the model sees their schema).


class ColumnSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(description="Field name in each row of the referenced list.")
    label: str | None = Field(default=None, description="Column heading; defaults to the key.")
    format: Format = Field(default="auto", description="How to show the value.")


class TableSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(description="Short table title.")
    result_id: str = Field(description="Stored tool result id, for example tr_2.")
    path: str = Field(
        default="",
        description="Dotted path to a list of row objects inside the result, e.g. 'zones'.",
    )
    columns: list[ColumnSpec] = Field(description="Columns to show, in order (1 to 12).")
    max_rows: int = Field(default=50, ge=1, le=MAX_TABLE_ROWS)
    newest_first: bool = Field(default=False, description="Show the last rows first.")


class IndicatorRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result_id: str = Field(description="A compute_indicator result id.")
    outputs: list[str] | None = Field(
        default=None, description="Output names to plot; all outputs when omitted."
    )


class ChartSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(description="Short chart title.")
    bars_result_id: str = Field(description="A get_ohlcv result id: the bars to draw.")
    indicators: list[IndicatorRef] = Field(default_factory=list)
    annotations: AnnotationScope = Field(
        default="this_turn",
        description=(
            "Drawings to overlay: 'this_turn' (proposed in this answer), 'chart' (every "
            "live drawing of the symbol on this timeframe) or 'none'."
        ),
    )


class TileSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(description="Tile caption.")
    result_id: str = Field(description="Stored tool result id.")
    path: str = Field(description="Dotted path to one value, e.g. 'summary.close'.")
    format: Format = "auto"
    change_path: str | None = Field(
        default=None, description="Optional dotted path to a change value shown under the tile."
    )
    change_format: Format = "percent"


class DashboardSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(description="Dashboard title.")
    tiles: list[TileSpec] = Field(description="Stat tiles (1 to 12).")
    tables: list[TableSpec] = Field(default_factory=list, description="Up to 3 small tables.")
    charts: list[ChartSpec] = Field(default_factory=list, description="Up to 2 small charts.")


@dataclass(frozen=True, slots=True)
class BlockRecord:
    kind: Literal["table", "chart", "dashboard"]
    title: str
    spec: dict[str, Any]
    payload: dict[str, Any]


# Value formatting.


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _looks_like_time(key: str, value: Any) -> bool:
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    named = key in _TIME_KEYS or key.endswith("_time") or key.endswith("_at")
    return named and _EPOCH_MIN <= value <= _EPOCH_MAX


def _price_text(value: float) -> str:
    if abs(value) >= 1:
        return f"{value:,.2f}"
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"


def _number_text(value: float) -> str:
    if float(value).is_integer() and abs(value) < 1e15:
        return f"{int(value):,}"
    return f"{value:,.4f}".rstrip("0").rstrip(".")


def format_value(value: Any, fmt: str = "auto", *, key: str = "") -> str:
    """A display string for one stored value (escaped later by the template)."""
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float) and not math.isfinite(value):
        return "-"
    if fmt == "text":
        return str(value)
    if fmt == "time" or (fmt == "auto" and _looks_like_time(key, value)):
        if _is_number(value) and _EPOCH_MIN <= float(value) <= _EPOCH_MAX:
            return time_label(int(value))
        return str(value)
    if not _is_number(value):
        if isinstance(value, (list, dict)):
            return f"[{len(value)} items]"
        return str(value)
    number = float(value)
    if fmt == "price":
        return _price_text(number)
    if fmt == "integer":
        return f"{round(number):,}"
    if fmt == "percent":
        return f"{number:+.2f}%"
    if fmt == "number":
        return _number_text(number)
    # auto
    return _number_text(number) if isinstance(value, int) else _price_text(number)


def direction(value: Any) -> str | None:
    if not _is_number(value) or not math.isfinite(float(value)) or value == 0:
        return None
    return "up" if value > 0 else "down"


# Reference resolution.


def _clean_title(value: str) -> str:
    text = " ".join(str(value).split())
    return text[:MAX_TITLE]


def _result(store: ToolResultStore, result_id: str) -> StoredResult:
    """A successful data result of this answer, or a BlockSpecError with the usable ids.

    Ids from earlier answers are not in this store (ids are numbered per
    session), and action results (a drawing, another block) only echo the
    model's own input, so neither may fill a block.
    """
    hints = {"known_result_ids": store.evidence_ids()}
    found = store.get(result_id.strip())
    if found is None:
        raise BlockSpecError(
            f"unknown result id {result_id!r}: reference a result of this answer (ids from "
            "earlier answers cannot be used; call the tool again)",
            hints=hints,
        )
    if not found.ok:
        raise BlockSpecError(
            f"{result_id} is a failed tool call; reference a successful result", hints=hints
        )
    if not found.is_evidence:
        raise BlockSpecError(
            f"{result_id} is a {found.tool} result, which only echoes your own input; "
            "reference a data result (get_ohlcv, compute_indicator, an analysis tool)",
            hints=hints,
        )
    return found


def _keys_at(node: Any) -> list[str]:
    if isinstance(node, Mapping):
        return [str(k) for k in node][:40]
    if isinstance(node, list):
        return [f"0..{len(node) - 1}"] if node else []
    return []


def resolve_path(data: Any, path: str, *, result_id: str = "") -> Any:
    """The value at ``path`` in ``data``; raises BlockSpecError with the keys available."""
    node = data
    walked: list[str] = []
    for part in [p for p in path.strip().split(".") if p != ""]:
        if isinstance(node, Mapping):
            if part not in node:
                raise BlockSpecError(
                    f"{result_id}: no key {part!r} at {'.'.join(walked) or 'the top level'}",
                    hints={"available_keys": _keys_at(node), "path_so_far": ".".join(walked)},
                )
            node = node[part]
        elif isinstance(node, list):
            try:
                index = int(part)
            except ValueError:
                raise BlockSpecError(
                    f"{result_id}: {'.'.join(walked) or 'the result'} is a list; "
                    f"use an index instead of {part!r}",
                    hints={"length": len(node)},
                ) from None
            if not -len(node) <= index < len(node):
                raise BlockSpecError(
                    f"{result_id}: index {index} is out of range", hints={"length": len(node)}
                )
            node = node[index]
        else:
            raise BlockSpecError(
                f"{result_id}: cannot go into {part!r}, the value at "
                f"{'.'.join(walked) or 'the top level'} is not an object or list"
            )
        walked.append(part)
    return node


def _rows(store: ToolResultStore, result_id: str, path: str) -> tuple[StoredResult, list[Any]]:
    stored = _result(store, result_id)
    node = resolve_path(stored.data, path, result_id=stored.result_id)
    if isinstance(node, Mapping):
        return stored, [node]
    if not isinstance(node, list):
        raise BlockSpecError(
            f"{result_id}: {path or 'the result'} is a single value, not rows; use a dashboard "
            "tile for one value"
        )
    return stored, node


# Tables.


def table_payload(spec: TableSpec, store: ToolResultStore) -> dict[str, Any]:
    if not 1 <= len(spec.columns) <= MAX_COLUMNS:
        raise BlockSpecError(f"a table needs 1 to {MAX_COLUMNS} columns")
    stored, rows = _rows(store, spec.result_id, spec.path)
    if rows and not all(isinstance(r, Mapping) for r in rows):
        raise BlockSpecError(
            f"{spec.result_id}: the rows at {spec.path or 'the top level'} are not objects",
            hints={"hint": "point path at a list of objects such as 'zones' or 'swings'"},
        )
    fields: list[str] = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(str(key))
    missing = [c.key for c in spec.columns if rows and c.key not in fields]
    if missing:
        raise BlockSpecError(
            f"{spec.result_id}: unknown column(s) {', '.join(missing)}",
            hints={"available_columns": fields[:40]},
        )
    total = len(rows)
    chosen = list(reversed(rows)) if spec.newest_first else list(rows)
    if not spec.newest_first and total > spec.max_rows:
        chosen = chosen[-spec.max_rows :]  # oldest first, but keep the recent end
    chosen = chosen[: spec.max_rows]
    columns = [
        {"key": c.key, "label": _clean_title(c.label or c.key), "format": c.format}
        for c in spec.columns
    ]
    body = [
        [
            {
                "value": row.get(c.key),
                "text": format_value(row.get(c.key), c.format, key=c.key),
                "direction": direction(row.get(c.key)) if c.format == "percent" else None,
            }
            for c in spec.columns
        ]
        for row in chosen
    ]
    return {
        "title": _clean_title(spec.title),
        "columns": columns,
        "rows": body,
        "total_rows": total,
        "shown_rows": len(body),
        "source": {"result_id": stored.result_id, "tool": stored.tool, "path": spec.path},
    }


def build_table(spec: TableSpec, store: ToolResultStore) -> BlockRecord:
    payload = table_payload(spec, store)
    return BlockRecord("table", payload["title"], spec.model_dump(), payload)


# Charts.


def _bars_of(store: ToolResultStore, result_id: str) -> tuple[StoredResult, dict[str, Any]]:
    stored = _result(store, result_id)
    data = stored.data
    if stored.tool != "get_ohlcv" or not isinstance(data, Mapping) or "bars" not in data:
        raise BlockSpecError(
            f"{result_id} is not a get_ohlcv result; call get_ohlcv and use its result id",
            hints={
                "ohlcv_result_ids": [
                    r.result_id for r in store.all() if r.ok and r.tool == "get_ohlcv"
                ]
            },
        )
    return stored, dict(data)


def _indicator_series(
    ref: IndicatorRef,
    store: ToolResultStore,
    bars_by_time: Mapping[int, Mapping[str, Any]],
    catalog: Any,
    timeframe: str,
) -> dict[str, Any]:
    from app.services.chart.chart_indicator_service import shape_series

    stored = _result(store, ref.result_id)
    data = stored.data
    if stored.tool != "compute_indicator" or not isinstance(data, Mapping) or "outputs" not in data:
        raise BlockSpecError(
            f"{ref.result_id} is not a compute_indicator result",
            hints={
                "indicator_result_ids": [
                    r.result_id for r in store.all() if r.ok and r.tool == "compute_indicator"
                ]
            },
        )
    if data.get("timeframe") not in (None, timeframe):
        raise BlockSpecError(
            f"{ref.result_id} was computed on {data.get('timeframe')}, the chart is {timeframe}"
        )
    outputs = dict(data.get("outputs") or {})
    if ref.outputs:
        unknown = [name for name in ref.outputs if name not in outputs]
        if unknown:
            raise BlockSpecError(
                f"{ref.result_id}: unknown output(s) {', '.join(unknown)}",
                hints={"available_outputs": list(outputs)},
            )
        outputs = {name: outputs[name] for name in ref.outputs}
    row = SimpleNamespace(id=None, name=str(data.get("indicator") or ""), params=data.get("params"))
    shaped = shape_series(
        row,  # type: ignore[arg-type]  (duck-typed: name, id, params)
        {**data, "outputs": outputs},
        catalog,
        bars=bars_by_time,
    )
    shaped["source"] = {"result_id": stored.result_id}
    return shaped


def chart_payload(
    spec: ChartSpec,
    store: ToolResultStore,
    *,
    catalog: Any,
    annotation_ids: Sequence[str] = (),
) -> dict[str, Any]:
    stored, data = _bars_of(store, spec.bars_result_id)
    bars = [b for b in data.get("bars") or [] if isinstance(b, Mapping)]
    if not bars:
        raise BlockSpecError(f"{spec.bars_result_id} has no bars to draw")
    bars = bars[-MAX_CHART_BARS:]
    if len(spec.indicators) > MAX_CHART_INDICATORS:
        raise BlockSpecError(f"at most {MAX_CHART_INDICATORS} indicators per chart")
    timeframe = str(data.get("timeframe") or "")
    by_time = {int(b["time"]): b for b in bars if _is_number(b.get("time"))}
    indicators = [
        _indicator_series(ref, store, by_time, catalog, timeframe) for ref in spec.indicators
    ]
    return {
        "title": _clean_title(spec.title),
        "symbol": data.get("symbol"),
        "exchange": data.get("exchange"),
        "timeframe": timeframe,
        "bars": bars,
        "indicators": indicators,
        "annotations": spec.annotations,
        "annotation_ids": list(annotation_ids) if spec.annotations == "this_turn" else [],
        "source": {
            "bars_result_id": stored.result_id,
            "indicator_result_ids": [ref.result_id for ref in spec.indicators],
        },
    }


def build_chart(
    spec: ChartSpec, store: ToolResultStore, *, catalog: Any, annotation_ids: Sequence[str] = ()
) -> BlockRecord:
    payload = chart_payload(spec, store, catalog=catalog, annotation_ids=annotation_ids)
    return BlockRecord("chart", payload["title"], spec.model_dump(), payload)


# Dashboards.


def tile_payload(spec: TileSpec, store: ToolResultStore) -> dict[str, Any]:
    stored = _result(store, spec.result_id)
    value = resolve_path(stored.data, spec.path, result_id=stored.result_id)
    if isinstance(value, (list, dict)):
        raise BlockSpecError(
            f"{spec.result_id}: {spec.path} is not a single value",
            hints={"available_keys": _keys_at(value)},
        )
    key = spec.path.rsplit(".", 1)[-1]
    tile: dict[str, Any] = {
        "label": _clean_title(spec.label),
        "value": value,
        "text": format_value(value, spec.format, key=key),
        "change": None,
        "change_text": None,
        "direction": None,
        "source": {"result_id": stored.result_id, "path": spec.path},
    }
    if spec.change_path:
        change = resolve_path(stored.data, spec.change_path, result_id=stored.result_id)
        if isinstance(change, (list, dict)):
            raise BlockSpecError(f"{spec.result_id}: {spec.change_path} is not a single value")
        tile["change"] = change
        tile["change_text"] = format_value(change, spec.change_format)
        tile["direction"] = direction(change)
    return tile


def build_dashboard(
    spec: DashboardSpec,
    store: ToolResultStore,
    *,
    catalog: Any,
    annotation_ids: Sequence[str] = (),
) -> BlockRecord:
    if not 1 <= len(spec.tiles) <= MAX_TILES:
        raise BlockSpecError(f"a dashboard needs 1 to {MAX_TILES} tiles")
    if len(spec.tables) > MAX_DASHBOARD_TABLES:
        raise BlockSpecError(f"at most {MAX_DASHBOARD_TABLES} tables in a dashboard")
    if len(spec.charts) > MAX_DASHBOARD_CHARTS:
        raise BlockSpecError(f"at most {MAX_DASHBOARD_CHARTS} charts in a dashboard")
    payload = {
        "title": _clean_title(spec.title),
        "tiles": [tile_payload(t, store) for t in spec.tiles],
        "tables": [table_payload(t, store) for t in spec.tables],
        "charts": [
            chart_payload(c, store, catalog=catalog, annotation_ids=annotation_ids)
            for c in spec.charts
        ],
    }
    return BlockRecord("dashboard", payload["title"], spec.model_dump(), payload)
