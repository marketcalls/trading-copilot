"""Opt-in live check of the Analyst's deterministic tools on real OpenAlgo bars (pytest -m live).

No model is involved. The analysis facades (app/services/analysis/service.py)
run on RELIANCE NSE over the top-down stack M / W / D / 1h and the custom 75m
timeframe, through the real OhlcvService and IndicatorService (the SDK's
ATR and ADX) against the user's local OpenAlgo. They print what the agent
would see (swings, trend state, balance zones, top-down alignment) and check
that the numbers hold together:

* swings alternate high, low, high (an equal swing replaces the label, not
  the kind), sit on the bar they name, and their price is that bar's high or
  low;
* every balance zone lies inside the bars it spans: its high is no higher
  than their highest high, its low no lower than their lowest low, and low <
  high;
* the trend state and the top-down alignment are from the fixed vocabulary.

The key comes from the same place as tests/live/test_live_openalgo.py (the
key stored in Settings, read-only, or COPILOT_LIVE_OPENALGO_KEY in the
command's environment). It is never printed or written. Bars are cached in
a throwaway SQLite file in the test's temp dir, so the user's database is
not touched.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from tests.live.test_live_openalgo import LiveTarget, live  # noqa: F401 (fixture)

pytestmark = [
    pytest.mark.live,
    pytest.mark.filterwarnings("ignore:The inplace keyword"),
]

STACK = ["M", "W", "D", "1h"]
CUSTOM = "75m"
TREND_STATES = {"uptrend", "downtrend", "sideways"}
ALIGNMENTS = {"aligned_up", "aligned_down", "mixed"}


@pytest.fixture(scope="module")
def analysis_db(live: LiveTarget, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Any]:  # noqa: F811
    """A throwaway database with the broker's intervals and the custom 75m timeframe."""
    from app.db.base import Base
    from app.services import timeframe_service
    from app.services.settings_service import SettingsService

    path = Path(tmp_path_factory.mktemp("live-analysis")) / "analysis.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    groups = asyncio.run(live.gateway.intervals())
    with factory() as db:
        timeframe_service.apply_discovery(db, groups, SettingsService())
        timeframe_service.create_custom_timeframe(db, CUSTOM)
        db.commit()
    yield factory
    engine.dispose()


def _deps(live: LiveTarget) -> Any:  # noqa: F811
    from app.services.analysis.loader import AnalysisDeps
    from app.services.indicator_service import IndicatorService
    from app.services.ohlcv_service import OhlcvService

    ohlcv = OhlcvService(live.gateway)
    return AnalysisDeps(ohlcv=ohlcv, indicators=IndicatorService(ohlcv))


async def _window_bars(db: Session, deps: Any, result: dict[str, Any]) -> list[dict[str, Any]]:
    """The bars of a result's window, through the same OHLCV service (cache hit)."""
    window = result["window"]
    loaded = await deps.ohlcv.get_bars(
        db, result["symbol"], result["exchange"], result["timeframe"], window["from"], window["to"]
    )
    return list(loaded.bars)


def _check_swings(swings: list[dict[str, Any]], bars: list[dict[str, Any]]) -> None:
    by_time = {int(b["time"]): b for b in bars}
    kinds = [s["kind"] for s in swings]
    for a, b in pairwise(kinds):
        assert a != b, f"swings do not alternate: {kinds}"
    for swing in swings:
        bar = by_time.get(int(swing["time"]))
        assert bar is not None, f"swing at {swing['time_ist']} is not a bar of the window"
        edge = bar["high"] if swing["kind"] == "high" else bar["low"]
        assert swing["price"] == pytest.approx(edge, abs=0.01), (swing, bar)
        assert swing["label"] in {"HH", "HL", "LH", "LL", None}


def _check_zones(zones: list[dict[str, Any]], bars: list[dict[str, Any]]) -> None:
    for zone in zones:
        inside = [b for b in bars if zone["start_time"] <= b["time"] <= zone["end_time"]]
        assert inside, f"zone {zone['start_time_ist']} spans no bars"
        top = max(b["high"] for b in inside)
        bottom = min(b["low"] for b in inside)
        assert zone["low"] < zone["high"], zone
        assert zone["high"] <= top + 0.01, (zone, top)
        assert zone["low"] >= bottom - 0.01, (zone, bottom)


def _print_structure(result: dict[str, Any]) -> None:
    trend = result["trend"]
    swings = result["swings"]
    zones = result["zones"]
    window = result["window"]
    print(
        f"\n{result['symbol']} {result['exchange']} {result['timeframe']}: "
        f"{window['bars']} bars {window['from_ist']} to {window['to_ist']}"
        f"{' (last bar forming)' if window.get('last_bar_incomplete') else ''}; "
        f"ATR {result.get('atr')}"
    )
    print(
        f"  trend {trend['state']} ({trend['strength']}), ADX {trend.get('adx')}, "
        f"+DI {trend.get('plus_di')}, -DI {trend.get('minus_di')}, close {trend.get('last_close')}"
    )
    tail = ", ".join(
        f"{s['label'] or ('EQ' if s.get('equal') else s['kind'][0].upper())} "
        f"{s['price']} {s['time_ist']}"
        for s in swings[-6:]
    )
    print(f"  swings {len(swings)}, last: {tail}")
    for zone in zones[-3:]:
        print(
            f"  zone {zone['start_time_ist']} to {zone['end_time_ist']}: "
            f"{zone['low']} to {zone['high']}, {zone['bars']} bars, touches "
            f"{zone['touches_high']}/{zone['touches_low']}, broken {zone['broken']}"
        )
    for warning in result.get("warnings") or []:
        print(f"  warning {warning['code']}: {warning['text']}")


@pytest.mark.parametrize("timeframe", [*STACK, CUSTOM])
def test_live_structure_per_timeframe(
    live: LiveTarget,  # noqa: F811
    analysis_db: Any,
    timeframe: str,
) -> None:
    from app.services.analysis import service

    deps = _deps(live)

    async def run() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        with analysis_db() as db:
            result = await service.analyze_structure(
                db, deps, live.symbol, live.exchange, timeframe
            )
            return result, await _window_bars(db, deps, result)

    result, bars = asyncio.run(run())
    _print_structure(result)
    assert result["timeframe"] == timeframe
    assert result["window"]["bars"] == len(bars) > 0
    assert result["trend"]["state"] in TREND_STATES
    _check_swings(result["swings"], bars)
    _check_zones(result["zones"], bars)


def test_live_top_down_alignment(live: LiveTarget, analysis_db: Any) -> None:  # noqa: F811
    from app.services.analysis import service

    deps = _deps(live)

    async def run() -> dict[str, Any]:
        with analysis_db() as db:
            return await service.analyze_top_down(
                db, deps, live.symbol, live.exchange, timeframes=STACK
            )

    result = asyncio.run(run())
    print(f"\nTop-down {result['symbol']} {result['exchange']}: {result['alignment']}")
    for view in result["per_timeframe"]:
        zone = view.get("active_zone")
        zone_text = f", active zone {zone['low']} to {zone['high']}" if zone else ""
        print(
            f"  {view['timeframe']}: {view['state']} ({view['strength']}), ADX {view['adx']}, "
            f"close {view['last_close']} at {view['last_time_ist']}{zone_text}"
            f"{', error ' + str(view['error']) if view.get('error') else ''}"
        )
    for conflict in result["conflicts"]:
        print(f"  conflict {conflict['kind']}: {conflict['text']}")
    assert result["timeframes"] == STACK
    assert result["alignment"] in ALIGNMENTS
    assert [v["timeframe"] for v in result["per_timeframe"]] == STACK
    for view in result["per_timeframe"]:
        assert view["error"] is None, view
        assert view["state"] in TREND_STATES
