"""Opt-in live check of the Research agent's tools on real OpenAlgo data (pytest -m live).

No model is involved. The Research tool functions (app/agents/tools/
research_tools.py) run bound to a ToolEnv built from the real services, the
same way the runner binds them for a turn, against the user's local
OpenAlgo:

* get_quotes reads RELIANCE, TCS and INFY on NSE in one multiquotes request;
  every row has a positive last price;
* get_ohlcv reads D history for each of them;
* compare_symbols ranks the three over the newest 20 D bars, with relative
  strength against NIFTY on NSE_INDEX when the broker serves index history
  (otherwise without a benchmark). The test checks the arithmetic against the
  bars it fetched itself: change in percent from the first to the last close,
  rank by that change, and rs_pct as the row's change minus the benchmark's.

The key comes from the same place as tests/live/test_live_openalgo.py (the
key stored in Settings, read-only, or COPILOT_LIVE_OPENALGO_KEY in the
command's environment). It is never printed or written. Bars are cached in a
throwaway SQLite file in the test's temp dir, so the user's database is not
touched.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.live.test_live_openalgo import LiveTarget, live  # noqa: F401 (fixture)

pytestmark = [
    pytest.mark.live,
    pytest.mark.filterwarnings("ignore:The inplace keyword"),
]

SYMBOLS = ["RELIANCE", "TCS", "INFY"]
BENCHMARK = "NSE_INDEX:NIFTY"
WINDOW = 20


@pytest.fixture(scope="module")
def research_db(live: LiveTarget, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Any]:  # noqa: F811
    """A throwaway database with the broker's intervals, for the OHLCV cache."""
    from app.db.base import Base
    from app.services import timeframe_service
    from app.services.settings_service import SettingsService

    path = Path(tmp_path_factory.mktemp("live-research")) / "research.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    groups = asyncio.run(live.gateway.intervals())
    with factory() as db:
        timeframe_service.apply_discovery(db, groups, SettingsService())
        db.commit()
    yield factory
    engine.dispose()


def _env(db: Any, live: LiveTarget) -> Any:  # noqa: F811
    """A ToolEnv over the real gateway, built like the runner builds one."""
    from app.agents.env import ToolEnv
    from app.agents.results import ToolResultStore
    from app.services.indicator_catalog import get_catalog
    from app.services.indicator_service import IndicatorService
    from app.services.market_service import MarketService
    from app.services.ohlcv_service import OhlcvService
    from app.services.settings_service import SettingsService

    ohlcv = OhlcvService(live.gateway)
    return ToolEnv(
        db=db,
        user_id=1,
        session_id="live-research",
        message_id="live-research",
        run_id="live-research",
        symbol="RELIANCE",
        exchange="NSE",
        timeframe="D",
        ohlcv=ohlcv,
        indicators=IndicatorService(ohlcv, get_catalog()),
        annotations=None,
        settings=SettingsService(),
        store=ToolResultStore(),
        market=MarketService(live.gateway),
        catalog=get_catalog(),
    )


def _run(env: Any, impl: Any, **kwargs: Any) -> dict[str, Any]:
    """The tool's full stored data (what render_table reads), from the tool function itself."""
    output = asyncio.run(impl(env, **kwargs))
    data: dict[str, Any] = output.data
    return data


def _bound(env: Any, impl: Any, **kwargs: Any) -> dict[str, Any]:
    """The answer the model would get, through the same wrapper Agno calls."""
    from app.agents.env import bind_tool

    body: dict[str, Any] = json.loads(asyncio.run(bind_tool(env, impl)(**kwargs)))
    return body


def test_live_quotes_for_three_symbols(live: LiveTarget, research_db: Any) -> None:  # noqa: F811
    from app.agents.tools.research_tools import get_quotes

    with research_db() as db:
        env = _env(db, live)
        data = _run(env, get_quotes, symbols=SYMBOLS, exchange="NSE")
        # The same call through the wrapper the agent uses gives a stored result id.
        bound = _bound(env, get_quotes, symbols=SYMBOLS, exchange="NSE")
    assert str(bound.get("result_id", "")).startswith("tr_"), bound
    quotes = {row["symbol"]: row for row in data["quotes"]}
    print("\nQuotes:")
    for symbol in SYMBOLS:
        row = quotes.get(symbol)
        assert row is not None, f"no quote for {symbol}: {data.get('errors')}"
        print(
            f"  {symbol}: ltp {row.get('ltp')} prev close {row.get('prev_close')}"
            f" change {row.get('change_pct')}%"
        )
        assert float(row["ltp"]) > 0


def test_live_daily_history_and_relative_strength(live: LiveTarget, research_db: Any) -> None:  # noqa: F811
    from app.agents.env import ToolError
    from app.agents.tools.market import get_ohlcv
    from app.agents.tools.research_tools import compare_symbols

    with research_db() as db:
        env = _env(db, live)
        closes: dict[str, list[float]] = {}
        for symbol in SYMBOLS:
            history = _run(
                env, get_ohlcv, symbol=symbol, exchange="NSE", timeframe="D", bars=WINDOW
            )
            bars = history["bars"]
            assert len(bars) == WINDOW, f"{symbol}: {len(bars)} D bars"
            closes[symbol] = [float(b["close"]) for b in bars]
            print(f"\n{symbol} D: {len(bars)} bars, last close {closes[symbol][-1]}")
        try:
            data = _run(
                env,
                compare_symbols,
                symbols=SYMBOLS,
                exchange="NSE",
                timeframe="D",
                bars=WINDOW,
                benchmark=BENCHMARK,
            )
        except ToolError as exc:
            print(f"\nNo benchmark history ({exc.message}); comparing without one.")
            data = _run(
                env, compare_symbols, symbols=SYMBOLS, exchange="NSE", timeframe="D", bars=WINDOW
            )

    rows = data["rows"]
    assert {r["symbol"] for r in rows} == set(SYMBOLS), data.get("errors")
    assert [r["rank"] for r in rows] == [1, 2, 3]
    changes = [r["change_pct"] for r in rows]
    assert changes == sorted(changes, reverse=True)
    bench = data.get("benchmark")
    print(f"\nRelative strength over {data['bars']} {data['timeframe']} bars:")
    print("  rank  symbol      last close   change %   rs vs NIFTY %")
    for row in rows:
        print(
            f"  {row['rank']:>4}  {row['symbol']:<10} {row['last_close']:>11}"
            f" {row['change_pct']:>9} {row.get('rs_pct', '')!s:>14}"
        )
        first, last = closes[row["symbol"]][0], closes[row["symbol"]][-1]
        # The comparison window is the same 20 D bars the history read returned.
        assert row["first_close"] == pytest.approx(first, abs=0.01)
        assert row["last_close"] == pytest.approx(last, abs=0.01)
        assert row["change_pct"] == pytest.approx(round((last - first) / first * 100, 2), abs=0.01)
        assert row["low"] <= row["last_close"] <= row["high"]
        if bench is not None:
            assert row["rs_pct"] == pytest.approx(row["change_pct"] - bench["change_pct"], abs=0.02)
    if bench is not None:
        print(f"  benchmark NIFTY change {bench['change_pct']}%")
