"""The Research agent's tools: pinned read-only allow-list, the arithmetic, the gateway calls.

The Research agent may read market data only. These tests pin its tool names,
prove no order, account or chart-changing tool is reachable through it, and
cover the new read-only gateway calls (multiquotes, expiry) against a fake
SDK client.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.adapters.openalgo.errors import INVALID_REQUEST, INVALID_RESPONSE, GatewayError
from app.adapters.openalgo.gateway import (
    ALLOWED_METHODS,
    PUBLIC_DATA_METHODS,
    Credentials,
    DataGateway,
)
from app.adapters.openalgo.ratelimit import RateLimiter
from app.agents import research, safety, tool_kinds
from app.agents.env import bind_tool
from app.agents.tools import research_tools
from app.agents.tools.research_tools import window_stats
from tests.fixtures.fake_openalgo import FAKE_API_KEY, NO_SLEEP_LIMITS, FakeFactory, FakeOpenAlgo
from tests.fixtures.indicator_fakes import FakeOhlcv, daily_bars
from tests.unit.test_agent_tools import make_env

PINNED_RESEARCH_TOOLS = {
    "list_timeframes",
    "get_ohlcv",
    "search_symbol",
    "get_quote",
    "get_current_month",
    "list_indicators",
    "describe_indicator",
    "compute_indicator",
    "detect_swings",
    "detect_balance_zones",
    "classify_trend",
    "top_down_summary",
    "render_table",
    "render_chart",
    "render_dashboard",
    "compare_symbols",
    "get_quotes",
    "get_symbol_info",
    "get_expiry_dates",
}

FORBIDDEN_FRAGMENTS = (
    "order",
    "position",
    "fund",
    "holding",
    "trade",
    "margin",
    "draw",
    "annotation",
    "lesson",
    "pin_",
    "set_",
    "delete",
    "cancel",
    "modify",
    "close",
    "web",
    "fetch",
    "browse",
)


def test_the_research_allow_list_is_pinned() -> None:
    assert set(safety.RESEARCH_TOOLS) == PINNED_RESEARCH_TOOLS
    assert set(research_tools.tool_names()) == PINNED_RESEARCH_TOOLS
    safety.check_research_tool_names(research_tools.tool_names())


def test_no_research_tool_can_trade_draw_or_browse() -> None:
    for name in safety.RESEARCH_TOOLS:
        assert not any(fragment in name for fragment in FORBIDDEN_FRAGMENTS), name
        assert not safety.looks_like_trading(name), name


def test_every_research_tool_is_a_data_or_render_tool() -> None:
    for name in safety.RESEARCH_TOOLS:
        kind = tool_kinds.kind_of(name)
        assert kind == "data" or name.startswith("render_"), (name, kind)
    for name in tool_kinds.RESEARCH_DATA_TOOLS:
        assert tool_kinds.kind_of(name) == "data"


@pytest.mark.parametrize(
    "extra", ["place_order", "get_positions", "get_funds", "draw_annotations", "web_search"]
)
def test_the_research_check_refuses_anything_else(extra: str) -> None:
    with pytest.raises(safety.UnsafeToolError):
        safety.check_research_tool_names([*research_tools.tool_names(), extra])


def test_the_research_agent_gets_only_its_tools(db: Session) -> None:
    from app.db.repositories import users as users_repo

    user = users_repo.create(db, "admin", "not-a-real-hash")
    db.commit()
    env = make_env(db, user.id)
    built = research_tools.build_research_tools(env)
    assert {fn.__name__ for fn in built} == PINNED_RESEARCH_TOOLS


def test_research_instructions_forbid_orders_and_the_web() -> None:
    text = "\n".join(research.build_instructions())
    assert "never place, modify or cancel orders" in text.lower()
    assert "no web" in text.lower() or "not browse" in text.lower() or "web" in text.lower()
    assert research.ROLE == "research"


# The arithmetic.


def test_window_stats_are_exact() -> None:
    bars = [
        {"time": 1, "open": 100, "high": 105, "low": 95, "close": 100, "volume": 10},
        {"time": 2, "open": 100, "high": 120, "low": 99, "close": 110, "volume": 30},
    ]
    stats = window_stats(bars)
    assert stats["change"] == 10.0 and stats["change_pct"] == 10.0
    assert (stats["high"], stats["low"]) == (120.0, 95.0)
    assert stats["range_pct"] == round((120 - 95) / 95 * 100, 2)
    assert stats["from_high_pct"] == round((110 - 120) / 120 * 100, 2)
    assert stats["avg_volume"] == 20
    with pytest.raises(ValueError):
        window_stats(bars[:1])
    with pytest.raises(ValueError):
        window_stats([*bars, {"time": 3, "close": None, "high": 1, "low": 1}])


def _user(db: Session) -> int:
    from app.db.repositories import users as users_repo

    user = users_repo.create(db, "admin", "not-a-real-hash")
    db.commit()
    return user.id


def _call(env: Any, impl: Any, **kwargs: Any) -> dict[str, Any]:
    body: dict[str, Any] = json.loads(asyncio.run(bind_tool(env, impl)(**kwargs)))
    return body


def test_compare_symbols_ranks_by_change_and_computes_relative_strength(db: Session) -> None:
    env = make_env(db, _user(db))
    env.ohlcv = FakeOhlcv(
        daily_bars(260),
        by_symbol={
            "TCS": daily_bars(260, seed=3.0),
            "INFY": daily_bars(260, seed=9.0),
            "NIFTY": daily_bars(260, seed=5.0),
        },
    )
    body = _call(
        env,
        research_tools.compare_symbols,
        symbols=["RELIANCE", "NSE:TCS", "INFY"],
        bars=20,
        benchmark="NSE_INDEX:NIFTY",
    )
    assert body["ok"] is True, body
    data = body["data"]
    rows = data["rows"]
    assert [r["rank"] for r in rows] == [1, 2, 3]
    changes = [r["change_pct"] for r in rows]
    assert changes == sorted(changes, reverse=True)
    assert {r["symbol"] for r in rows} == {"RELIANCE", "TCS", "INFY"}
    bench = data["benchmark"]
    assert bench["symbol"] == "NIFTY" and bench["exchange"] == "NSE_INDEX"
    for row in rows:
        assert row["bars"] == 20
        assert row["rs_pct"] == round(row["change_pct"] - bench["change_pct"], 2)
    # The result is stored as data, so blocks and fact checks can cite it.
    assert body["result_id"].startswith("tr_")


def test_compare_symbols_validates_its_input(db: Session) -> None:
    env = make_env(db, _user(db))
    too_many = [f"S{i}" for i in range(research_tools.MAX_SYMBOLS + 1)]
    assert _call(env, research_tools.compare_symbols, symbols=too_many)["ok"] is False
    assert _call(env, research_tools.compare_symbols, symbols=[])["ok"] is False
    assert _call(env, research_tools.compare_symbols, symbols=["TCS"], bars=1)["ok"] is False


@dataclass
class _Market:
    calls: list[tuple[str, Any]] = field(default_factory=list)

    async def get_quotes(self, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        self.calls.append(("quotes", pairs))
        return [
            {"symbol": "TCS", "exchange": "NSE", "ltp": 110.0, "prev_close": 100.0},
            {"symbol": "BAD", "exchange": "NSE", "error": "no quote returned"},
        ]

    async def get_symbol_info(self, symbol: str, exchange: str) -> dict[str, Any]:
        return {"symbol": symbol, "exchange": exchange, "tick_size": 0.05}

    async def get_expiries(self, symbol: str, exchange: str, kind: str) -> dict[str, Any]:
        self.calls.append(("expiry", (symbol, exchange, kind)))
        return {
            "symbol": symbol,
            "exchange": exchange,
            "instrument_type": kind,
            "expiries": ["24-DEC-26", "31-DEC-26"],
        }


def test_get_quotes_computes_change_and_keeps_errors(db: Session) -> None:
    market = _Market()
    env = make_env(db, _user(db), market=market)
    body = _call(env, research_tools.get_quotes, symbols=["TCS", "BAD"])
    assert body["ok"] is True
    quote = body["data"]["quotes"][0]
    assert quote["change"] == 10.0 and quote["change_pct"] == 10.0
    assert body["data"]["errors"] == [
        {"symbol": "BAD", "exchange": "NSE", "error": "no quote returned"}
    ]
    assert market.calls == [("quotes", [("TCS", "NSE"), ("BAD", "NSE")])]


def test_get_expiry_dates_lists_rows(db: Session) -> None:
    market = _Market()
    env = make_env(db, _user(db), market=market)
    body = _call(env, research_tools.get_expiry_dates, symbol="NIFTY")
    assert body["data"]["rows"] == [
        {"expiry": "24-DEC-26", "index": 1},
        {"expiry": "31-DEC-26", "index": 2},
    ]
    assert market.calls == [("expiry", ("NIFTY", "NFO", "options"))]


# The gateway's new read-only calls.


class _Source:
    def load(self) -> Credentials:
        return Credentials(host="http://127.0.0.1:5000", api_key=FAKE_API_KEY)

    def mark_used(self) -> None:
        pass


@dataclass
class ResearchFake(FakeOpenAlgo):
    multi_answer: Any = None
    expiry_answer: Any = None
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def multiquotes(self, **kwargs: Any) -> Any:
        self.calls.append(("multiquotes", kwargs))
        return self.multi_answer

    def expiry(self, **kwargs: Any) -> Any:
        self.calls.append(("expiry", kwargs))
        return self.expiry_answer


def _gateway(fake: ResearchFake) -> DataGateway:
    return DataGateway(
        _Source(), limiter=RateLimiter(NO_SLEEP_LIMITS), client_factory=FakeFactory(fake)
    )


def test_multi_quotes_parses_quotes_and_per_symbol_errors() -> None:
    fake = ResearchFake(
        multi_answer={
            "status": "success",
            "results": [
                {"symbol": "tcs", "exchange": "nse", "data": {"ltp": 3500.5, "prev_close": 3400}},
                {"symbol": "XYZ", "exchange": "NSE", "error": "x" * 500},
                "garbage",
            ],
        }
    )
    rows = asyncio.run(_gateway(fake).multi_quotes(items=[("tcs", "nse"), ("XYZ", "NSE")]))
    assert rows[0]["symbol"] == "TCS" and rows[0]["ltp"] == 3500.5
    assert rows[1]["symbol"] == "XYZ" and len(rows[1]["error"]) <= 160
    assert len(rows) == 2
    assert fake.calls == [
        (
            "multiquotes",
            {
                "symbols": [
                    {"symbol": "TCS", "exchange": "NSE"},
                    {"symbol": "XYZ", "exchange": "NSE"},
                ]
            },
        )
    ]


def test_multi_quotes_refuses_bad_input_and_answers() -> None:
    gw = _gateway(ResearchFake(multi_answer={"status": "success"}))
    with pytest.raises(GatewayError) as empty:
        asyncio.run(gw.multi_quotes(items=[]))
    assert empty.value.error_type == INVALID_REQUEST
    with pytest.raises(GatewayError) as many:
        asyncio.run(gw.multi_quotes(items=[(f"S{i}", "NSE") for i in range(21)]))
    assert many.value.error_type == INVALID_REQUEST
    with pytest.raises(GatewayError) as bad:
        asyncio.run(gw.multi_quotes(items=[("TCS", "NSE")]))
    assert bad.value.error_type == INVALID_RESPONSE


def test_expiry_dates_parses_and_validates() -> None:
    fake = ResearchFake(expiry_answer={"status": "success", "data": ["24-DEC-26", "31-DEC-26"]})
    dates = asyncio.run(
        _gateway(fake).expiry_dates(symbol="nifty", exchange="nfo", instrument_type="Options")
    )
    assert dates == ["24-DEC-26", "31-DEC-26"]
    assert fake.calls == [
        ("expiry", {"symbol": "NIFTY", "exchange": "NFO", "instrumenttype": "options"})
    ]
    gw = _gateway(fake)
    for kwargs in (
        {"symbol": "NIFTY", "exchange": "NSE", "instrument_type": "options"},
        {"symbol": "NIFTY", "exchange": "NFO", "instrument_type": "spot"},
    ):
        with pytest.raises(GatewayError) as info:
            asyncio.run(gw.expiry_dates(**kwargs))
        assert info.value.error_type == INVALID_REQUEST


def test_order_and_account_endpoints_stay_unreachable() -> None:
    for name in (
        "placeorder",
        "placesmartorder",
        "basketorder",
        "splitorder",
        "modifyorder",
        "cancelorder",
        "cancelallorder",
        "closeposition",
        "orderstatus",
        "openposition",
        "orderbook",
        "tradebook",
        "positionbook",
        "holdings",
        "funds",
        "margin",
    ):
        assert name not in ALLOWED_METHODS
    assert "multiquotes" in ALLOWED_METHODS and "expiry" in ALLOWED_METHODS
    for name in PUBLIC_DATA_METHODS:
        assert not any(f in name for f in ("order", "position", "fund", "holding", "margin"))


def test_compare_symbols_leaves_out_a_window_that_covers_other_dates(db: Session) -> None:
    """Review fix: a short or stale window is never ranked or given rs_pct."""
    env = make_env(db, _user(db))
    full = daily_bars(260, seed=5.0)
    env.ohlcv = FakeOhlcv(
        daily_bars(260),
        by_symbol={
            "TCS": daily_bars(260, seed=3.0),
            "NEWIPO": daily_bars(260, seed=9.0)[-8:],  # listed 8 sessions ago
            "STALE": daily_bars(250, seed=7.0),  # its last bar is older
            "NIFTY": full,
        },
    )
    assert env.ohlcv.by_symbol["NEWIPO"][-1]["time"] == full[-1]["time"]
    body = _call(
        env,
        research_tools.compare_symbols,
        symbols=["RELIANCE", "TCS", "NEWIPO", "STALE"],
        bars=20,
        benchmark="NSE_INDEX:NIFTY",
    )
    assert body["ok"] is True, body
    data = body["data"]
    assert {r["symbol"] for r in data["rows"]} == {"RELIANCE", "TCS"}
    assert [r["rank"] for r in data["rows"]] == [1, 2]
    errors = {e["symbol"]: e for e in data["errors"]}
    assert set(errors) == {"NEWIPO", "STALE"}
    assert errors["NEWIPO"]["window_mismatch"] is True
    assert "8 bars" in errors["NEWIPO"]["error"] and "20 bars" in errors["NEWIPO"]["error"]
    assert "rs_pct" not in errors["NEWIPO"]
    assert any("window_mismatch" in note for note in body.get("notes", [])), body

    # Without a benchmark the most common window is the reference.
    body = _call(
        env, research_tools.compare_symbols, symbols=["RELIANCE", "TCS", "NEWIPO"], bars=20
    )
    data = body["data"]
    assert {r["symbol"] for r in data["rows"]} == {"RELIANCE", "TCS"}
    assert all("rs_pct" not in r for r in data["rows"])
    assert [e["symbol"] for e in data["errors"]] == ["NEWIPO"]


def test_align_rows_is_exact_on_bars_and_both_ends() -> None:
    ref = {"bars": 3, "first_time": 1, "last_time": 3, "first_label": "a", "last_label": "c"}
    same = {"symbol": "A", "exchange": "NSE", **ref}
    shifted = {"symbol": "B", "exchange": "BSE", **ref, "first_time": 0}
    aligned, mismatched = research_tools.align_rows([same, shifted], ref, against="x")
    assert aligned == [same]
    assert [m["symbol"] for m in mismatched] == ["B"]
