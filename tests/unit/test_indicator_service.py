"""IndicatorService: fetch with warm-up, compute, trim, name outputs, NaN to null."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import numpy as np
import pytest
from sqlalchemy.orm import Session

from app.adapters.openalgo.indicators import library
from app.services.indicator_catalog import IndicatorCatalog, build_catalog
from app.services.indicator_compute import IndicatorComputeError
from app.services.indicator_params import IndicatorParamError, UnknownIndicatorError
from app.services.indicator_service import (
    MAX_BATCH,
    IndicatorDataError,
    IndicatorService,
    approx_lookback_seconds,
    describe_indicator,
    list_categories,
    list_indicators,
)
from tests.fixtures.indicator_fakes import FakeOhlcv, LegacyFakeOhlcv, after_last, daily_bars

TA = library()


@pytest.fixture(scope="module")
def catalog() -> IndicatorCatalog:
    return build_catalog()


def service_for(
    ohlcv: Any, catalog: IndicatorCatalog, bars: list[dict[str, Any]]
) -> IndicatorService:
    return IndicatorService(ohlcv, catalog, clock=lambda: after_last(bars))


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def closes(bars: list[dict[str, Any]]) -> np.ndarray:
    return np.asarray([b["close"] for b in bars], dtype="float64")


# Discovery.


def test_list_indicators_filters(catalog: IndicatorCatalog) -> None:
    everything = list_indicators(catalog=catalog)
    assert len(everything) == len(catalog.specs)
    assert {"name", "category", "params", "outputs", "available", "plot"} <= set(everything[0])
    trend = list_indicators("trend", catalog=catalog)
    assert len(trend) == 20 and all(item["category"] == "trend" for item in trend)
    assert [i["name"] for i in list_indicators(search="supertrend", catalog=catalog)] == [
        "supertrend"
    ]
    with pytest.raises(IndicatorParamError, match="unknown category"):
        list_indicators("astrology", catalog=catalog)


def test_describe_and_categories(catalog: IndicatorCatalog) -> None:
    info = describe_indicator("bbands", catalog=catalog)
    assert [p["name"] for p in info["params"]] == ["source", "period", "std_dev"]
    assert info["params"][1] == {
        "name": "period",
        "type": "int",
        "default": 20,
        "required": False,
        "min": 1,
        "max": 1000,
    }
    assert [o["name"] for o in info["outputs"]] == ["upper_band", "middle_band", "lower_band"]
    assert info["warmup"] == {"expression": "period - 1", "default_bars": 19, "anchor_periods": 0}
    with pytest.raises(UnknownIndicatorError):
        describe_indicator("nope", catalog=catalog)
    cats = list_categories(catalog=catalog)
    assert len(cats) == 9 and sum(c["count"] for c in cats) == len(catalog.specs)


# Compute: the newest N bars.


def test_last_n_bars_are_trimmed_after_warmup(db: Session, catalog: IndicatorCatalog) -> None:
    bars = daily_bars(400)
    fake = FakeOhlcv(bars)
    result = run(
        service_for(fake, catalog, bars).compute_indicator(
            db, "RELIANCE", "NSE", "D", "sma", {"period": 20}, bars=50
        )
    )
    assert result["time"] == [b["time"] for b in bars[-50:]]
    assert list(result["outputs"]) == ["sma"] and len(result["outputs"]["sma"]) == 50
    meta = result["meta"]
    assert meta["warmup"] == 19 and meta["warmup_available"] == 19 and meta["warmup_satisfied"]
    assert meta["bars_used"] == 69 and meta["bars"] == 50
    assert meta["timeframe"] == "D" and meta["base"] == "D" and meta["incomplete_last_bar"] is False
    # The window is the tail of a full-history computation: trimming is aligned.
    full = np.asarray(TA.sma(closes(bars), 20))
    np.testing.assert_allclose(result["outputs"]["sma"], full[-50:])
    assert fake.calls[0]["warmup_bars"] == 50 + 19


def test_warmup_follows_the_requested_params(db: Session, catalog: IndicatorCatalog) -> None:
    bars = daily_bars(400)
    fake = FakeOhlcv(bars)
    run(
        service_for(fake, catalog, bars).compute_indicator(
            db, "X", "NSE", "D", "rsi", {"period": 10}, bars=30
        )
    )
    assert fake.calls[0]["warmup_bars"] == 30 + 60


def test_recursive_indicator_values_are_settled_after_warmup(
    db: Session, catalog: IndicatorCatalog
) -> None:
    """The EMA over the padded window matches the EMA over all history closely."""
    bars = daily_bars(600)
    result = run(
        service_for(FakeOhlcv(bars), catalog, bars).compute_indicator(
            db, "X", "NSE", "D", "ema", {"period": 20}, bars=40
        )
    )
    full = np.asarray(TA.ema(closes(bars), 20))[-40:]
    np.testing.assert_allclose(result["outputs"]["ema"], full, rtol=1e-5)


def test_short_history_flags_warmup_and_returns_nulls(
    db: Session, catalog: IndicatorCatalog
) -> None:
    bars = daily_bars(30)
    result = run(
        service_for(FakeOhlcv(bars), catalog, bars).compute_indicator(
            db, "X", "NSE", "D", "sma", {"period": 20}, bars=25
        )
    )
    values = result["outputs"]["sma"]
    assert result["meta"]["warmup_available"] == 5 and not result["meta"]["warmup_satisfied"]
    assert values[:14] == [None] * 14 and values[14] is not None
    json.dumps(result, allow_nan=False)  # no NaN leaks into JSON


def test_tuple_outputs_are_mapped_to_names(db: Session, catalog: IndicatorCatalog) -> None:
    bars = daily_bars(300)
    result = run(
        service_for(FakeOhlcv(bars), catalog, bars).compute_indicator(
            db, "X", "NSE", "D", "macd", None, bars=20
        )
    )
    assert list(result["outputs"]) == ["macd_line", "signal_line", "histogram"]
    out = result["outputs"]
    for line, signal, hist in zip(
        out["macd_line"], out["signal_line"], out["histogram"], strict=True
    ):
        assert hist == pytest.approx(line - signal)
    assert [o["style"] for o in result["output_info"]] == ["line", "line", "histogram"]


def test_boolean_outputs_come_back_as_booleans(db: Session, catalog: IndicatorCatalog) -> None:
    bars = daily_bars(200)
    result = run(
        service_for(FakeOhlcv(bars), catalog, bars).compute_indicator(
            db, "X", "NSE", "D", "fractals", None, bars=100
        )
    )
    ups = result["outputs"]["fractal_up"]
    assert all(type(v) is bool for v in ups) and any(ups)
    assert result["output_info"][0]["type"] == "bool"


# Compute: a time window.


def test_from_to_window_with_warmup_before_it(db: Session, catalog: IndicatorCatalog) -> None:
    bars = daily_bars(300)
    start, end = bars[200]["time"], bars[249]["time"]
    fake = FakeOhlcv(bars)
    result = run(
        service_for(fake, catalog, bars).compute_indicator(
            db, "X", "NSE", "D", "atr", None, from_ts=start, to_ts=end
        )
    )
    assert result["time"] == [b["time"] for b in bars[200:250]]
    assert result["meta"]["warmup"] == 84 and result["meta"]["warmup_available"] == 84
    assert all(v is not None for v in result["outputs"]["atr"])
    assert fake.calls[0]["from_ts"] == start and fake.calls[0]["warmup_bars"] == 84


def test_window_and_bars_together_keep_the_newest(db: Session, catalog: IndicatorCatalog) -> None:
    bars = daily_bars(300)
    result = run(
        service_for(FakeOhlcv(bars), catalog, bars).compute_indicator(
            db,
            "X",
            "NSE",
            "D",
            "sma",
            {"period": 5},
            from_ts=bars[100]["time"],
            to_ts=bars[199]["time"],
            bars=10,
        )
    )
    assert result["time"] == [b["time"] for b in bars[190:200]]


def test_legacy_get_bars_falls_back_to_an_estimated_lookback(
    db: Session, catalog: IndicatorCatalog
) -> None:
    bars = daily_bars(400)
    fake = LegacyFakeOhlcv(bars)
    result = run(
        service_for(fake, catalog, bars).compute_indicator(
            db, "X", "NSE", "D", "sma", {"period": 20}, bars=50
        )
    )
    assert len(result["time"]) == 50 and result["meta"]["warmup_satisfied"]
    assert fake.calls[0]["from_ts"] < bars[-70]["time"]


def test_lookback_estimate_is_generous(db: Session) -> None:
    day = 86400
    assert approx_lookback_seconds(db, "D", "NSE", 100) >= 100 * 7 / 5 * day
    assert approx_lookback_seconds(db, "5m", "NSE", 75) >= day  # one NSE session
    assert approx_lookback_seconds(db, "W", "NSE", 10) >= 70 * day
    assert approx_lookback_seconds(db, "2D", "NSE", 10) >= 20 * day
    assert approx_lookback_seconds(db, "Q", "NSE", 4) >= 365 * day
    assert approx_lookback_seconds(db, "D", "NSE", 0) == 0


# Timeframes, flags and errors.


def test_custom_timeframe_code_is_passed_through(db: Session, catalog: IndicatorCatalog) -> None:
    bars = daily_bars(200)
    fake = FakeOhlcv(bars, source="custom", base_interval="5m", last_incomplete=True)
    result = run(
        service_for(fake, catalog, bars).compute_indicator(
            db, "X", "NSE", "75m", "rsi", None, bars=20
        )
    )
    assert fake.calls[0]["interval"] == "75m"
    meta = result["meta"]
    assert meta["timeframe"] == "75m" and meta["base"] == "5m" and meta["source"] == "custom"
    assert meta["incomplete_last_bar"] is True


def test_incomplete_flag_only_when_the_forming_bar_is_returned(
    db: Session, catalog: IndicatorCatalog
) -> None:
    bars = daily_bars(200)
    # get_bars answered past to_ts (whole-day widening) including the forming bar.
    fake = FakeOhlcv(bars, last_incomplete=True, ignore_to=True)
    service = service_for(fake, catalog, bars)
    window = {"from_ts": bars[100]["time"], "to_ts": bars[150]["time"]}
    result = run(service.compute_indicator(db, "X", "NSE", "D", "rsi", None, **window))
    assert result["time"][-1] == bars[150]["time"]
    assert result["meta"]["incomplete_last_bar"] is False
    latest = run(service.compute_indicator(db, "X", "NSE", "D", "rsi", None, bars=5))
    assert latest["meta"]["incomplete_last_bar"] is True


def test_no_bars_with_errors_raises_data_error(db: Session, catalog: IndicatorCatalog) -> None:
    fake = FakeOhlcv([], errors=[{"error_type": "connection_error", "message": "refused"}])
    bars = daily_bars(5)
    with pytest.raises(IndicatorDataError) as info:
        run(
            service_for(fake, catalog, bars).compute_indicator(
                db, "X", "NSE", "D", "rsi", None, bars=10
            )
        )
    assert info.value.error_type == "connection_error"


def test_sdk_refusal_raises_for_a_single_indicator(db: Session, catalog: IndicatorCatalog) -> None:
    bars = daily_bars(40)
    with pytest.raises(IndicatorComputeError):
        run(
            service_for(FakeOhlcv(bars), catalog, bars).compute_indicator(
                db, "X", "NSE", "D", "sma", {"period": 900}, bars=10
            )
        )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"bars": 0}, "bars must be between"),
        ({"bars": 10_000}, "bars must be between"),
        ({"from_ts": 10, "to_ts": 5}, "from must not be after to"),
        ({"from_ts": -1}, "must not be negative"),
        ({"bars": 2.5}, "whole number"),
    ],
)
def test_window_arguments_are_validated(
    db: Session, catalog: IndicatorCatalog, kwargs: dict[str, Any], message: str
) -> None:
    bars = daily_bars(50)
    with pytest.raises(IndicatorParamError, match=message):
        run(
            service_for(FakeOhlcv(bars), catalog, bars).compute_indicator(
                db, "X", "NSE", "D", "rsi", None, **kwargs
            )
        )


# Second symbol.


def test_correlation_fetches_and_aligns_the_second_symbol(
    db: Session, catalog: IndicatorCatalog
) -> None:
    bars = daily_bars(200)
    index = [dict(b, close=b["close"] * 3.0) for b in bars[10:]]  # starts later
    fake = FakeOhlcv(bars, by_symbol={"NIFTY": index})
    result = run(
        service_for(fake, catalog, bars).compute_indicator(
            db,
            "X",
            "NSE",
            "D",
            "correlation",
            {"symbol2": "nifty", "exchange2": "NSE_INDEX", "period": 10},
            bars=50,
        )
    )
    second = [c for c in fake.calls if c["symbol"] == "NIFTY"]
    assert second and second[0]["exchange"] == "NSE_INDEX" and second[0]["warmup_bars"] == 0
    np.testing.assert_allclose(result["outputs"]["correlation"], 1.0, atol=1e-9)
    assert result["params"]["symbol2"] == "NIFTY"


# Batch.


def test_batch_shares_bars_and_reports_per_item_errors(
    db: Session, catalog: IndicatorCatalog
) -> None:
    bars = daily_bars(300)
    fake = FakeOhlcv(bars)
    result = run(
        service_for(fake, catalog, bars).compute_indicators_batch(
            db,
            "X",
            "NSE",
            "D",
            [
                {"id": "fast", "name": "ema", "params": {"period": 9}},
                {"id": "bands", "name": "bbands", "params": {}},
                {"name": "sma", "params": {"period": 1000}},
            ],
            bars=30,
        )
    )
    assert len(fake.calls) == 1  # one fetch for all three
    assert fake.calls[0]["warmup_bars"] == min(5000, 30 + 999)
    assert len(result["time"]) == 30
    fast, bands, broken = result["results"]
    assert fast["id"] == "fast" and len(fast["outputs"]["ema"]) == 30
    assert list(bands["outputs"]) == ["upper_band", "middle_band", "lower_band"]
    assert broken["error"]["error_type"] == "compute_error" and broken["outputs"] == {}


def test_batch_validation_fails_the_whole_call(db: Session, catalog: IndicatorCatalog) -> None:
    bars = daily_bars(50)
    service = service_for(FakeOhlcv(bars), catalog, bars)
    with pytest.raises(IndicatorParamError, match="indicator 2: rsi: unknown parameter"):
        run(
            service.compute_indicators_batch(
                db,
                "X",
                "NSE",
                "D",
                [{"name": "sma", "params": {"period": 3}}, {"name": "rsi", "params": {"x": 1}}],
            )
        )
    with pytest.raises(IndicatorParamError, match="at most"):
        run(
            service.compute_indicators_batch(
                db, "X", "NSE", "D", [{"name": "rsi"}] * (MAX_BATCH + 1)
            )
        )
    with pytest.raises(IndicatorParamError, match="no indicators"):
        run(service.compute_indicators_batch(db, "X", "NSE", "D", []))
