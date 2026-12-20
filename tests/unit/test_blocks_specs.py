"""Render blocks: every value comes from a stored tool result, specs fail loudly.

The model only names result ids, paths and columns; these tests pin that
the numbers in a block are the stored ones and that a bad reference comes
back as a BlockSpecError with hints the model can act on.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from app.agents import blocks
from app.agents.blocks import (
    BlockSpecError,
    ChartSpec,
    ColumnSpec,
    DashboardSpec,
    IndicatorRef,
    TableSpec,
    TileSpec,
)
from app.agents.results import MAX_MODEL_BYTES, ToolResultStore
from tests.fixtures.indicator_fakes import daily_bars

BARS = daily_bars(30)
ZONES = [
    {"start_time": BARS[2]["time"], "high": 1012.5, "low": 990.25, "touches_high": 3},
    {"start_time": BARS[12]["time"], "high": 1050.0, "low": 1020.75, "touches_high": 2},
]


def _store() -> ToolResultStore:
    store = ToolResultStore()
    store.add(
        "get_ohlcv",
        {"bars": 30},
        ok=True,
        data={
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "timeframe": "D",
            "count": len(BARS),
            "summary": {"close": 1033.4, "change_pct": -1.25},
            "bars": BARS,
        },
        summary="30 D bars",
    )
    store.add(
        "detect_balance_zones",
        {},
        ok=True,
        data={"zones": ZONES, "count": 2, "summary": {"last_close": 1033.4}},
    )
    store.add("get_quote", {}, ok=False, data={"message": "no quote"})
    store.add(
        "compute_indicator",
        {"name": "ema"},
        ok=True,
        data={
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "timeframe": "D",
            "indicator": "ema",
            "params": {"period": 5},
            "time": [b["time"] for b in BARS],
            "outputs": {"ema": [None] * 4 + [b["close"] for b in BARS[4:]]},
        },
    )
    return store


def test_table_values_are_the_stored_values() -> None:
    spec = TableSpec(
        title="Zones",
        result_id="tr_2",
        path="zones",
        columns=[
            ColumnSpec(key="high", label="High", format="price"),
            ColumnSpec(key="touches_high", label="Touches", format="integer"),
            ColumnSpec(key="start_time", label="Start", format="time"),
        ],
    )
    record = blocks.build_table(spec, _store())
    assert record.kind == "table"
    payload = record.payload
    assert [[c["value"] for c in row[:2]] for row in payload["rows"]] == [
        [1012.5, 3],
        [1050.0, 2],
    ]
    assert payload["rows"][0][0]["text"] == "1,012.50"
    assert payload["rows"][0][1]["text"] == "3"
    assert payload["source"] == {
        "result_id": "tr_2",
        "tool": "detect_balance_zones",
        "path": "zones",
    }
    assert payload["total_rows"] == payload["shown_rows"] == 2
    json.dumps(payload)  # stored as JSON


def test_table_newest_first_and_row_cap() -> None:
    spec = TableSpec(
        title="Bars",
        result_id="tr_1",
        path="bars",
        columns=[ColumnSpec(key="close")],
        max_rows=5,
        newest_first=True,
    )
    payload = blocks.table_payload(spec, _store())
    assert payload["total_rows"] == 30 and payload["shown_rows"] == 5
    assert payload["rows"][0][0]["value"] == BARS[-1]["close"]


def test_unknown_result_id_lists_the_known_ones() -> None:
    spec = TableSpec(title="x", result_id="tr_9", path="zones", columns=[ColumnSpec(key="high")])
    with pytest.raises(BlockSpecError) as caught:
        blocks.table_payload(spec, _store())
    assert caught.value.hints["known_result_ids"] == ["tr_1", "tr_2", "tr_4"]


def test_failed_result_cannot_be_rendered() -> None:
    spec = TableSpec(title="x", result_id="tr_3", columns=[ColumnSpec(key="message")])
    with pytest.raises(BlockSpecError, match="failed tool call"):
        blocks.table_payload(spec, _store())


def test_unknown_column_and_path_have_hints() -> None:
    spec = TableSpec(title="x", result_id="tr_2", path="zones", columns=[ColumnSpec(key="mid")])
    with pytest.raises(BlockSpecError) as caught:
        blocks.table_payload(spec, _store())
    assert "high" in caught.value.hints["available_columns"]
    spec = TableSpec(title="x", result_id="tr_2", path="zonez", columns=[ColumnSpec(key="high")])
    with pytest.raises(BlockSpecError) as caught:
        blocks.table_payload(spec, _store())
    assert "zones" in caught.value.hints["available_keys"]


def test_resolve_path_indices_and_errors() -> None:
    data = {"a": [{"b": 1}, {"b": 2}]}
    assert blocks.resolve_path(data, "a.-1.b") == 2
    assert blocks.resolve_path(data, "a.0") == {"b": 1}
    with pytest.raises(BlockSpecError, match="out of range"):
        blocks.resolve_path(data, "a.5")
    with pytest.raises(BlockSpecError, match="is a list"):
        blocks.resolve_path(data, "a.b")
    with pytest.raises(BlockSpecError, match="not an object"):
        blocks.resolve_path(data, "a.0.b.c")


def test_specs_reject_extra_fields_and_values() -> None:
    # The model cannot smuggle literal numbers into a block.
    with pytest.raises(ValidationError):
        TableSpec.model_validate(
            {"title": "x", "result_id": "tr_1", "columns": [{"key": "close"}], "rows": [[1]]}
        )
    with pytest.raises(ValidationError):
        TileSpec.model_validate({"label": "x", "result_id": "tr_1", "path": "a", "value": 5})


def test_dashboard_tiles_read_paths() -> None:
    spec = DashboardSpec(
        title="RELIANCE",
        tiles=[
            TileSpec(
                label="Close",
                result_id="tr_1",
                path="summary.close",
                format="price",
                change_path="summary.change_pct",
                change_format="percent",
            ),
            TileSpec(label="Zones", result_id="tr_2", path="count", format="integer"),
        ],
        tables=[
            TableSpec(
                title="Zones", result_id="tr_2", path="zones", columns=[ColumnSpec(key="low")]
            )
        ],
    )
    record = blocks.build_dashboard(spec, _store(), catalog=None)
    close, zones = record.payload["tiles"]
    assert close["value"] == 1033.4 and close["text"] == "1,033.40"
    assert close["change_text"] == "-1.25%" and close["direction"] == "down"
    assert zones["text"] == "2"
    assert record.payload["tables"][0]["rows"][1][0]["value"] == 1020.75


def test_tile_must_be_a_single_value() -> None:
    spec = DashboardSpec(title="x", tiles=[TileSpec(label="Zones", result_id="tr_2", path="zones")])
    with pytest.raises(BlockSpecError, match="not a single value"):
        blocks.build_dashboard(spec, _store(), catalog=None)


def test_chart_needs_an_ohlcv_result() -> None:
    with pytest.raises(BlockSpecError) as caught:
        blocks.build_chart(ChartSpec(title="x", bars_result_id="tr_2"), _store(), catalog=None)
    assert caught.value.hints["ohlcv_result_ids"] == ["tr_1"]


def test_chart_copies_bars_and_indicator_values() -> None:
    from app.services.indicator_catalog import get_catalog

    record = blocks.build_chart(
        ChartSpec(
            title="RELIANCE D",
            bars_result_id="tr_1",
            indicators=[IndicatorRef(result_id="tr_4")],
            annotations="this_turn",
        ),
        _store(),
        catalog=get_catalog(),
        annotation_ids=["a1"],
    )
    payload = record.payload
    assert payload["bars"] == BARS
    assert payload["symbol"] == "RELIANCE" and payload["timeframe"] == "D"
    assert payload["annotation_ids"] == ["a1"]
    series = payload["indicators"][0]
    values = [p["value"] for p in series["outputs"][0]["data"] if "value" in p]
    assert values[-1] == BARS[-1]["close"]
    with pytest.raises(BlockSpecError, match="unknown output"):
        blocks.build_chart(
            ChartSpec(
                title="x",
                bars_result_id="tr_1",
                indicators=[IndicatorRef(result_id="tr_4", outputs=["nope"])],
            ),
            _store(),
            catalog=get_catalog(),
        )


@pytest.mark.parametrize(
    ("value", "fmt", "key", "expected"),
    [
        (None, "auto", "", "-"),
        (True, "auto", "", "yes"),
        (float("nan"), "price", "", "-"),
        (1234.5, "price", "", "1,234.50"),
        (12345, "integer", "", "12,345"),
        (2.5, "percent", "", "+2.50%"),
        ("<b>", "text", "", "<b>"),
        ([1, 2], "auto", "", "[2 items]"),
    ],
)
def test_format_value(value: Any, fmt: str, key: str, expected: str) -> None:
    assert blocks.format_value(value, fmt, key=key) == expected


def test_time_values_are_ist_labels() -> None:
    label = blocks.format_value(BARS[0]["time"], "auto", key="time")
    assert label and not label.isdigit()


# The results store.


def test_store_ids_and_persist_hook() -> None:
    seen: list[str] = []
    store = ToolResultStore(persist=lambda r: seen.append(r.result_id))
    first = store.add("get_quote", {"symbol": "X"}, ok=True, data={"ltp": 1.0})
    second = store.add("get_quote", {}, ok=False, data={"message": "nope"})
    assert (first.result_id, second.result_id) == ("tr_1", "tr_2")
    assert seen == ["tr_1", "tr_2"]
    assert "tr_1" in store and len(store) == 2
    body = json.loads(second.model_payload())
    assert body == {"result_id": "tr_2", "ok": False, "error": {"message": "nope"}}


def test_store_limit() -> None:
    store = ToolResultStore(limit=1)
    store.add("x", {}, ok=True, data=1)
    assert store.full
    with pytest.raises(OverflowError):
        store.add("x", {}, ok=True, data=2)


def test_model_view_is_capped_with_notes() -> None:
    store = ToolResultStore()
    big = {"rows": [{"i": i, "pad": "x" * 50} for i in range(2000)]}
    stored = store.add("get_ohlcv", {}, ok=True, data=big)
    payload = stored.model_payload()
    assert len(payload.encode()) <= MAX_MODEL_BYTES + 2048
    body = json.loads(payload)
    assert body["notes"]
    # The full data stays stored for blocks.
    assert len(stored.data["rows"]) == 2000


def test_non_finite_numbers_are_json_safe() -> None:
    store = ToolResultStore()
    stored = store.add("x", {}, ok=True, data={"a": float("inf"), "b": [float("nan")]})
    json.loads(stored.model_payload())
    assert stored.data == {"a": None, "b": [None]}
