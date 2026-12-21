"""Async analysis facades: saved prefs, overrides, windows, SDK ATR and ADX, fallbacks, JSON.

Two set-ups:
- the real IndicatorService (openalgo.ta ATR and ADX) over FakeOhlcv, a
  stubbed get_bars, to prove the facades use the SDK indicators end to end;
- fully stubbed bars and indicators, where every number is controlled.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from typing import Any

import numpy as np
import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.adapters.openalgo.indicators import library
from app.services.analysis import service
from app.services.analysis.loader import AnalysisDataError, AnalysisDeps
from app.services.analysis.prefs import AnalysisPrefs, save_analysis_prefs
from app.services.analysis.summary import summarize_bars
from app.services.indicator_catalog import IndicatorCatalog, build_catalog
from app.services.indicator_service import IndicatorService
from app.services.ohlcv_service import BarsRequestError
from app.services.settings_service import SettingsService
from tests.fixtures.analysis import DAY0, hl_bars, ohlc_bars, path_bars
from tests.fixtures.analysis.stubs import stub_deps
from tests.fixtures.indicator_fakes import FakeOhlcv, after_last, daily_bars

UP = [100, 110, 105, 115, 108, 120, 113]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def json_safe(payload: Any) -> Any:
    return json.loads(json.dumps(payload, allow_nan=False))


@pytest.fixture(scope="module")
def catalog() -> IndicatorCatalog:
    return build_catalog()


@pytest.fixture
def real() -> tuple[AnalysisDeps, FakeOhlcv, list[dict[str, Any]], IndicatorCatalog]:
    bars = daily_bars(400)
    ohlcv = FakeOhlcv(bars)
    cat = build_catalog()
    clock = lambda: after_last(bars)  # noqa: E731
    deps = AnalysisDeps(
        ohlcv=ohlcv, indicators=IndicatorService(ohlcv, cat, clock=clock), clock=clock
    )
    return deps, ohlcv, bars, cat


# With the real IndicatorService (SDK ATR and ADX).


def test_structure_end_to_end_with_sdk_indicators(db: Session, real: Any) -> None:
    deps, ohlcv, bars, _ = real
    result = run(service.analyze_structure(db, deps, "reliance", "nse", "D"))
    assert json_safe(result) == result
    assert result["tool"] == "market_structure"
    assert (result["symbol"], result["exchange"], result["timeframe"]) == ("RELIANCE", "NSE", "D")
    window = result["window"]
    assert window["bars"] == AnalysisPrefs().analysis_bars
    assert window["to"] == bars[-1]["time"]
    assert window["from"] == bars[-300]["time"]
    assert window["to_ist"].count("-") == 2 and "IST" not in window["to_ist"]
    # The newest 300 bars were asked for as warm-up before "now".
    assert ohlcv.calls[0]["warmup_bars"] == 300
    # ATR equals the SDK's own ATR on the same bars (no hand-written maths).
    ta = library()
    highs = np.asarray([b["high"] for b in bars], dtype="float64")
    lows = np.asarray([b["low"] for b in bars], dtype="float64")
    closes = np.asarray([b["close"] for b in bars], dtype="float64")
    expected_atr = float(np.asarray(ta.atr(highs, lows, closes, 14))[-1])
    assert result["atr"] == pytest.approx(expected_atr, abs=1e-3)
    expected_adx = np.asarray(ta.adx(highs, lows, closes, 14)[2])[-1]
    assert result["trend"]["adx"] == pytest.approx(float(expected_adx), abs=0.01)
    assert result["trend"]["state"] in {"uptrend", "downtrend", "sideways"}
    assert result["trend"]["strength"] in {"weak", "moderate", "strong"}
    assert result["swings"] and result["counts"]["total"] >= result["counts"]["reported"]
    assert len(result["swings"]) <= AnalysisPrefs().max_swings_reported
    assert result["summary"]["bars"] == 300
    # 400 bars of history leave 100 warm-up bars before the window: enough
    # for ATR(14) but short of what the service wants for ADX(14), and the
    # analysis says so instead of passing it silently.
    assert [w["code"] for w in result["warnings"]] == ["adx_warmup_short"]


def test_saved_prefs_drive_the_tools(db: Session, real: Any) -> None:
    deps, *_ = real
    default = run(service.analyze_swings(db, deps, "RELIANCE", "NSE", "D"))
    save_analysis_prefs(db, {"pivot_left": 8, "pivot_right": 8, "analysis_bars": 200})
    tuned = run(service.analyze_swings(db, deps, "RELIANCE", "NSE", "D"))
    assert tuned["params"]["pivot_left"] == 8 and tuned["params"]["pivot_right"] == 8
    assert tuned["window"]["bars"] == 200
    assert tuned["counts"]["total"] < default["counts"]["total"]


def test_overrides_apply_per_call_and_are_validated(db: Session, real: Any) -> None:
    deps, *_ = real
    result = run(
        service.analyze_swings(
            db,
            deps,
            "RELIANCE",
            "NSE",
            "D",
            overrides={"swing_method": "zigzag", "zigzag_mode": "percent", "zigzag_pct": 2},
        )
    )
    assert result["params"]["swing_method"] == "zigzag"
    kinds = [s["kind"] for s in result["swings"]]
    assert all(a != b for a, b in itertools.pairwise(kinds))
    with pytest.raises(ValidationError):
        run(service.analyze_swings(db, deps, "RELIANCE", "NSE", "D", overrides={"pivot_left": 0}))
    with pytest.raises(ValueError, match="unknown analysis parameter"):
        run(service.analyze_swings(db, deps, "RELIANCE", "NSE", "D", overrides={"strength": 3}))
    # Overrides are never saved.
    assert service.resolve_prefs(db).swing_method == "pivot"


def test_explicit_window(db: Session, real: Any) -> None:
    deps, ohlcv, bars, _ = real
    from_ts, to_ts = bars[100]["time"], bars[199]["time"]
    result = run(
        service.analyze_balance(db, deps, "RELIANCE", "NSE", "D", from_ts=from_ts, to_ts=to_ts)
    )
    assert (result["window"]["from"], result["window"]["to"]) == (from_ts, to_ts)
    assert result["window"]["bars"] == 100
    assert ohlcv.calls[0]["from_ts"] == from_ts and ohlcv.calls[0]["warmup_bars"] == 0
    assert json_safe(result) == result
    for zone in result["zones"]:
        assert from_ts <= zone["start_time"] <= zone["end_time"] <= to_ts


def test_top_down_on_the_saved_default_stack(db: Session, real: Any) -> None:
    deps, ohlcv, *_ = real
    result = run(service.analyze_top_down(db, deps, "RELIANCE", "NSE"))
    assert result["timeframes"] == ["M", "W", "D", "1h"]
    assert {c["interval"] for c in ohlcv.calls} >= {"M", "W", "D", "1h"}
    assert result["alignment"] in {"aligned_up", "aligned_down", "mixed"}
    assert json_safe(result) == result
    SettingsService().set(db, "default_tf_stack", ["W", "D"])
    assert run(service.analyze_top_down(db, deps, "RELIANCE", "NSE"))["timeframes"] == ["W", "D"]


def test_deterministic(db: Session, real: Any) -> None:
    deps, *_ = real
    first = run(service.analyze_structure(db, deps, "RELIANCE", "NSE", "D"))
    second = run(service.analyze_structure(db, deps, "RELIANCE", "NSE", "D"))
    assert first == second


# With stubbed bars and indicators.


def test_trend_facade_uses_stubbed_adx(db: Session) -> None:
    deps, _, indicators = stub_deps(
        {"D": path_bars(UP)}, adx={"adx": 45.0, "plus_di": 30.0, "minus_di": 10.0}
    )
    result = run(service.analyze_trend(db, deps, "INFY", "NSE", "D"))
    assert result["trend"]["state"] == "uptrend"
    assert result["trend"]["strength"] == "strong"
    assert result["atr"] == 1.0
    assert [c["name"] for c in indicators.calls] == ["atr", "adx"]


def test_swings_facade_skips_adx(db: Session) -> None:
    deps, _, indicators = stub_deps({"D": path_bars(UP)})
    result = run(service.analyze_swings(db, deps, "INFY", "NSE", "D"))
    assert [c["name"] for c in indicators.calls] == ["atr"]
    assert result["swings"][0]["time"] == DAY0 + 5 * 86_400
    assert result["swings"][0]["time_ist"] == "2026-01-10"


def test_missing_atr_falls_back_to_percent_modes_with_a_warning(db: Session) -> None:
    deps, _, _ = stub_deps({"D": path_bars(UP)}, fail={"atr"})
    overrides = {"swing_method": "zigzag", "zigzag_mode": "atr", "balance_mode": "atr"}
    result = run(service.analyze_structure(db, deps, "INFY", "NSE", "D", overrides=overrides))
    assert result["atr"] is None
    assert result["params"]["zigzag_mode"] == "percent"
    assert result["params"]["balance_mode"] == "percent"
    assert [w["code"] for w in result["warnings"]] == ["atr_unavailable", "atr_unavailable"]


def test_missing_adx_leaves_strength_unknown(db: Session) -> None:
    deps, _, _ = stub_deps({"D": path_bars(UP)}, fail={"adx"})
    result = run(service.analyze_trend(db, deps, "INFY", "NSE", "D"))
    assert result["trend"]["strength"] == "unknown"
    assert [w["code"] for w in result["warnings"]] == ["adx_unavailable"]


def test_no_bars_raises_with_the_fetch_error(db: Session) -> None:
    deps, ohlcv, _ = stub_deps({"D": []})
    with pytest.raises(AnalysisDataError) as info:
        run(service.analyze_trend(db, deps, "INFY", "NSE", "D"))
    assert info.value.error_type == "no_data"
    ohlcv.errors.append({"error_type": "connection_error", "message": "OpenAlgo is down"})
    with pytest.raises(AnalysisDataError) as info:
        run(service.analyze_trend(db, deps, "INFY", "NSE", "D"))
    assert info.value.to_dict() == {"error_type": "connection_error", "message": "OpenAlgo is down"}


def test_bad_request_propagates(db: Session) -> None:
    deps, ohlcv, _ = stub_deps({"D": path_bars(UP)})
    ohlcv.failures["7x"] = BarsRequestError("unknown timeframe 7x")
    with pytest.raises(BarsRequestError):
        run(service.analyze_swings(db, deps, "INFY", "NSE", "7x"))


def test_last_bar_incomplete_is_reported(db: Session) -> None:
    deps, ohlcv, _ = stub_deps({"D": path_bars(UP)})
    ohlcv.last_incomplete = True
    result = run(service.summarize_window(db, deps, "INFY", "NSE", "D"))
    assert result["window"]["last_bar_incomplete"] is True
    # A window ending before the newest bar holds final bars only.
    to_ts = path_bars(UP)[10]["time"]
    early = run(service.summarize_window(db, deps, "INFY", "NSE", "D", to_ts=to_ts, bars=5))
    assert early["window"]["last_bar_incomplete"] is False
    assert early["window"]["bars"] == 5


def test_top_down_facade_validates_a_passed_stack(db: Session) -> None:
    series = {tf: path_bars(UP) for tf in ("W", "D", "2h")}
    deps, _, _ = stub_deps(series)
    result = run(service.analyze_top_down(db, deps, "INFY", "NSE", timeframes=["2H", "D", "W"]))
    assert result["timeframes"] == ["W", "D", "2h"]
    assert result["alignment"] == "aligned_up"
    assert result["params"]["topdown_bars"] == AnalysisPrefs().topdown_bars
    with pytest.raises(ValidationError):
        run(service.analyze_top_down(db, deps, "INFY", "NSE", timeframes=["D", "D"]))


# The OHLCV summary (pure).


def test_summarize_bars() -> None:
    bars = path_bars(UP)
    summary = summarize_bars(bars, intraday=False, last_atr=2.26)
    assert summary["bars"] == 31
    assert summary["open"] == 100.0 and summary["close"] == 113.0
    assert summary["high"] == 120.5 and summary["high_time"] == bars[25]["time"]
    assert summary["low"] == 99.5 and summary["low_time"] == bars[0]["time"]
    assert summary["change"] == 13.0 and summary["change_pct"] == 13.0
    assert summary["close_position"] == pytest.approx((113 - 99.5) / 21, abs=1e-3)
    assert summary["atr"] == 2.26 and summary["atr_pct"] == 2.0
    assert summary["recent_closes"] == [118.6, 117.2, 115.8, 114.4, 113.0]
    assert json_safe(summary) == summary
    assert summarize_bars([], intraday=False) == {"bars": 0}


# The forming bar (review finding: repainting).

PEAK_HIGHS = [1200.0, 1210.0, 1220.0, 1230.0, 1240.0, 1250.0, 1261.0, 1250.0, 1245.0]


def _peak_series(last_high: float) -> list[dict[str, Any]]:
    highs = [*PEAK_HIGHS, last_high]
    return hl_bars(highs, [h - 10 for h in highs])


def _swings_with(db: Session, last_high: float, *, forming: bool) -> dict[str, Any]:
    deps, ohlcv, _ = stub_deps({"D": _peak_series(last_high)})
    ohlcv.last_incomplete = forming
    overrides = {"pivot_left": 3, "pivot_right": 3}
    return run(service.analyze_structure(db, deps, "INFY", "NSE", "D", overrides=overrides))


def test_changing_only_the_forming_bar_does_not_change_confirmed_swings(db: Session) -> None:
    # The forming bar has reached 1255 so far, then trades 1265.
    first = _swings_with(db, 1255.0, forming=True)
    later = _swings_with(db, 1265.0, forming=True)
    assert first["swings"] == later["swings"]
    assert first["zones"] == later["zones"]
    # Bar 6 (1261) needs three final bars after it; only two exist yet.
    assert all(s["index"] != 6 for s in first["swings"])
    assert first["window"]["confirmed_bars"] == 9 and first["window"]["bars"] == 10


def test_a_final_last_bar_still_confirms_swings(db: Session) -> None:
    # The same bars when the last one is final: 1255 confirms the 1261 high,
    # 1265 does not. That difference is exactly what the forming bar must
    # not be allowed to cause.
    confirmed = _swings_with(db, 1255.0, forming=False)
    gone = _swings_with(db, 1265.0, forming=False)
    assert any(s["index"] == 6 and s["kind"] == "high" for s in confirmed["swings"])
    assert all(s["index"] != 6 for s in gone["swings"])


def test_forming_close_is_provisional_evidence(db: Session) -> None:
    result = _swings_with(db, 1255.0, forming=True)
    trend = result["trend"]
    assert trend["last_close_provisional"] is True
    forming = [e for e in trend["evidence"] if e["code"] == "forming_bar"]
    assert len(forming) == 1 and forming[0]["provisional"] is True
    final = _swings_with(db, 1255.0, forming=False)["trend"]
    assert final["last_close_provisional"] is False
    assert all(e["code"] != "forming_bar" for e in final["evidence"])


def _box_then(last: tuple[float, float, float, float]) -> list[dict[str, Any]]:
    rows: list[tuple[float, float, float, float]] = []
    for i in range(12):
        if i % 2 == 0:
            rows.append((102.5, 104.0, 101.0, 102.5))
        else:
            rows.append((101.5, 103.0, 100.0, 101.5))
    return ohlc_bars([*rows, last])


def test_a_forming_close_outside_a_zone_is_only_a_provisional_break(db: Session) -> None:
    overrides = {"balance_max_height_atr": 4.5}
    deps, ohlcv, _ = stub_deps({"D": _box_then((104.0, 108.0, 104.0, 107.0))})
    ohlcv.last_incomplete = True
    zone = run(service.analyze_balance(db, deps, "INFY", "NSE", "D", overrides=overrides))["zones"][
        0
    ]
    assert zone["broken"] is None and zone["provisional_break"] == "up"
    ohlcv.last_incomplete = False
    final = run(service.analyze_balance(db, deps, "INFY", "NSE", "D", overrides=overrides))[
        "zones"
    ][0]
    assert final["broken"] == "up" and final["provisional_break"] is None


def test_top_down_uses_final_bars_only(db: Session) -> None:
    series = {"D": _peak_series(1255.0), "W": _peak_series(1255.0)}
    deps, ohlcv, _ = stub_deps(series)
    ohlcv.last_incomplete = True
    overrides = {"pivot_left": 3, "pivot_right": 3}
    first = run(
        service.analyze_top_down(
            db, deps, "INFY", "NSE", timeframes=["W", "D"], overrides=overrides
        )
    )
    series["D"][-1]["high"] = 1265.0
    series["W"][-1]["high"] = 1265.0
    later = run(
        service.analyze_top_down(
            db, deps, "INFY", "NSE", timeframes=["W", "D"], overrides=overrides
        )
    )
    for a, b in zip(first["per_timeframe"], later["per_timeframe"], strict=True):
        assert a["last_swings"] == b["last_swings"]
        assert a["last_close_provisional"] is True


def test_short_indicator_history_is_a_warning(db: Session) -> None:
    deps, _, _ = stub_deps({"D": path_bars(UP)}, warmup_short={"atr", "adx"})
    result = run(service.analyze_trend(db, deps, "INFY", "NSE", "D"))
    assert [w["code"] for w in result["warnings"]] == ["atr_warmup_short", "adx_warmup_short"]


# Re-check token cost: each zone carries its closes for the Analyst's edge check.


def test_zones_carry_the_closes_of_their_span() -> None:
    from app.services.analysis.balance import detect_balance_zones as detect
    from app.services.analysis.prefs import AnalysisPrefs
    from app.services.skills.replay import _atr_values
    from tests.fixtures.replay_fixtures import balance_series

    bars = balance_series()
    prefs = AnalysisPrefs()
    zones = detect(bars, prefs, _atr_values(bars, prefs.atr_period))
    assert zones
    for zone in zones:
        closes = [float(b["close"]) for b in bars[zone.start_index : zone.end_index + 1]]
        out = zone.to_dict(intraday=False)["closes"]
        assert out["highest"] == max(closes) and out["lowest"] == min(closes)
        assert out["above_high"] == sum(1 for c in closes if c > zone.high)
        assert out["below_low"] == sum(1 for c in closes if c < zone.low)
