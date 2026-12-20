"""The Analyst's tools against a real database, fake bars and stubbed analysis.

Each tool is called through its bound Agno-facing wrapper (as the agent
would), so these tests also cover result storage, error mapping, the tool
call budget and the stop flag.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import UTC, datetime, time
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.openalgo import exchanges
from app.agents.env import AttachedImage, ToolEnv, TurnLimits, bind_tool
from app.agents.results import ToolResultStore
from app.agents.tools import ALL_TOOLS, analysis, build_tools, market
from app.db.models import Annotation
from app.db.repositories import users as users_repo
from app.services.chart.annotation_service import AnnotationService
from app.services.chart.symbols import SymbolService
from app.services.indicator_catalog import get_catalog
from app.services.indicator_service import IndicatorService
from app.services.settings_service import SettingsService
from tests.fixtures.indicator_fakes import FakeOhlcv, after_last, daily_bars

BARS = daily_bars(260)


class FakeSymbols:
    async def symbol_info(self, *, symbol: str, exchange: str) -> dict[str, Any]:
        return {"symbol": symbol, "exchange": exchange, "tick_size": 0.05, "lot_size": 1}


class FakeMarket:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def get_quote(self, symbol: str, exchange: str) -> dict[str, Any]:
        self.calls.append(("quote", (symbol, exchange)))
        return {"ltp": 101.5, "change_pct": 0.4}

    async def search_symbol(self, query: str, exchange: str | None) -> dict[str, Any]:
        self.calls.append(("search", (query, exchange)))
        return {"query": query, "results": [{"symbol": f"S{i}"} for i in range(80)]}


@pytest.fixture
def user_id(db: Session) -> int:
    user = users_repo.create(db, "admin", "not-a-real-hash")
    db.commit()
    return user.id


def _clock() -> datetime:
    return after_last(BARS)


def make_env(db: Session, user_id: int, **extra: Any) -> ToolEnv:
    ohlcv = FakeOhlcv(BARS)
    indicators = IndicatorService(ohlcv, get_catalog(), clock=_clock)
    annotations = AnnotationService(
        ohlcv,
        symbols=SymbolService(FakeSymbols(), clock=_clock),
        indicators=indicators,
        clock=_clock,
    )
    blocks: list[Any] = []

    def save_block(record: Any) -> str:
        blocks.append(record)
        return f"blk{len(blocks)}"

    env = ToolEnv(
        db=db,
        user_id=user_id,
        session_id="s1",
        message_id="m1",
        run_id="run-1",
        symbol="RELIANCE",
        exchange="NSE",
        timeframe="D",
        ohlcv=ohlcv,
        indicators=indicators,
        annotations=annotations,
        settings=SettingsService(),
        store=ToolResultStore(),
        model_provider="chatgpt_plan",
        model_slug="plan-alpha",
        catalog=get_catalog(),
        clock=_clock,
        **extra,
    )
    env.save_block = save_block
    env.saved_blocks = blocks  # type: ignore[attr-defined]
    return env


def call(env: ToolEnv, tool_name: str, **kwargs: Any) -> dict[str, Any]:
    impl = next(i for i in ALL_TOOLS if i.__name__ == tool_name)
    raw = asyncio.run(bind_tool(env, impl)(**kwargs))
    body: dict[str, Any] = json.loads(raw)
    return body


def _hline(index: int, time_value: int | None = None) -> dict[str, Any]:
    bar = BARS[index]
    return {
        "tool": "hline",
        "semantic": "support",
        "points": [{"time": time_value or bar["time"], "price": bar["low"]}],
    }


def _off_grid(index: int) -> int:
    day = exchanges.ist_date(BARS[index]["time"])
    return int(datetime.combine(day, time(0, 0), tzinfo=UTC).timestamp())


# Binding and schemas.


def test_bound_tools_hide_env_and_keep_docs(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    tools = build_tools(env)
    assert [t.__name__ for t in tools] == [i.__name__ for i in ALL_TOOLS]
    for tool in tools:
        params = inspect.signature(tool).parameters
        assert "env" not in params
        assert tool.__doc__


def test_agno_builds_a_schema_for_every_tool(db: Session, user_id: int) -> None:
    from agno.tools.function import Function

    env = make_env(db, user_id)
    for tool in build_tools(env):
        function = Function.from_callable(tool)
        function.process_entrypoint()
        schema = function.parameters
        assert schema["type"] == "object", tool.__name__
        assert "env" not in schema.get("properties", {})
    draw = Function.from_callable(
        build_tools(env)[[t.__name__ for t in ALL_TOOLS].index("draw_annotations")]
    )
    draw.process_entrypoint()
    assert "annotations" in draw.parameters["required"]


# Market and indicators.


def test_get_ohlcv_stores_all_bars_but_shows_a_compact_view(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    body = call(env, "get_ohlcv", bars=120)
    assert body["ok"] and body["result_id"] == "tr_1"
    assert "bars" not in body["data"]
    assert len(body["data"]["recent_bars"]) <= 20
    assert body["data"]["summary"]["close"] == BARS[-1]["close"]
    stored = env.store.get("tr_1")
    assert stored is not None and len(stored.data["bars"]) == 120
    assert stored.data["bars"][-1]["close"] == BARS[-1]["close"]


def test_get_ohlcv_validates_counts(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    body = call(env, "get_ohlcv", bars=0)
    assert body["ok"] is False and body["error"]["message"]
    body = call(env, "get_ohlcv", from_time=10, to_time=5)
    assert body["ok"] is False and "from_time" in body["error"]["message"]


def test_quote_and_search_use_the_market_service(db: Session, user_id: int) -> None:
    market_service = FakeMarket()
    env = make_env(db, user_id, market=market_service)
    quote = call(env, "get_quote")
    assert quote["ok"] and quote["data"]["ltp"] == 101.5
    found = call(env, "search_symbol", query="REL")
    assert found["ok"] and len(found["data"]["results"]) == market.MAX_SEARCH_RESULTS
    assert found["notes"]
    assert market_service.calls == [("quote", ("RELIANCE", "NSE")), ("search", ("REL", None))]


def test_quote_without_a_market_service_fails_cleanly(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    body = call(env, "get_quote")
    assert body["ok"] is False and "not available" in body["error"]["message"]


def test_indicator_catalogue_tools(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    listed = call(env, "list_indicators", search="ema")
    assert listed["ok"]
    described = call(env, "describe_indicator", name="ema")
    assert described["ok"]
    unknown = call(env, "describe_indicator", name="not_an_indicator")
    assert unknown["ok"] is False


def test_compute_indicator_values_and_param_errors(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    body = call(env, "compute_indicator", name="ema", params={"period": 10}, bars=100)
    assert body["ok"], body
    stored = env.store.get(body["result_id"])
    assert stored is not None and stored.data["indicator"] == "ema"
    values = [v for v in next(iter(stored.data["outputs"].values())) if v is not None]
    assert values and len(stored.data["time"]) == 100
    bad = call(env, "compute_indicator", name="ema", params={"length": 10})
    assert bad["ok"] is False and "period" in bad["error"]["message"]


def test_add_and_remove_indicator_emit_chart_changed(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    added = call(env, "add_indicator_to_chart", name="ema", params={"period": 20})
    assert added["ok"], added
    events = env.take_events()
    assert events and events[0][0] == "chart_changed"
    indicator_id = env.store.get(added["result_id"]).data["id"]  # type: ignore[union-attr]
    removed = call(env, "remove_indicator", indicator_id=indicator_id)
    assert removed["ok"], removed
    assert env.take_events()[0][0] == "chart_changed"


def test_timeframe_tools(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    listed = call(env, "list_timeframes")
    assert listed["ok"]
    # No broker intervals were discovered in this database: a clear failure.
    created = call(env, "create_custom_timeframe", code="75m")
    assert created["ok"] is False and "timeframes" in created["error"]["message"]


# Analysis (the facades are stubbed: the analysis service has its own tests).


def test_analysis_tools_call_the_facades_with_overrides(
    db: Session, user_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.analysis import service

    seen: dict[str, Any] = {}

    async def fake_balance(
        db: Any, deps: Any, symbol: str, exchange: str, timeframe: str, **kw: Any
    ) -> dict[str, Any]:
        seen.update(symbol=symbol, exchange=exchange, timeframe=timeframe, **kw)
        return {"tool": "detect_balance_zones", "zones": [{"high": 2.0, "low": 1.0}], "count": 1}

    async def fake_top_down(
        db: Any, deps: Any, symbol: str, exchange: str, **kw: Any
    ) -> dict[str, Any]:
        seen["top_down"] = kw
        return {"alignment": "mixed", "per_timeframe": []}

    monkeypatch.setattr(service, "analyze_balance", fake_balance)
    monkeypatch.setattr(service, "analyze_top_down", fake_top_down)
    env = make_env(db, user_id)
    body = call(env, "detect_balance_zones", timeframe="W", overrides={"balance_min_bars": 6})
    assert body["ok"] and body["summary"] == "1 balance zones on RELIANCE W"
    assert seen["symbol"] == "RELIANCE" and seen["timeframe"] == "W"
    assert seen["overrides"] == {"balance_min_bars": 6}
    top = call(env, "top_down_summary", timeframes=["W", "D"])
    assert top["ok"] and seen["top_down"]["timeframes"] == ["W", "D"]


def test_analysis_data_errors_become_failed_results(
    db: Session, user_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.analysis import service
    from app.services.analysis.loader import AnalysisDataError

    async def failing(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise AnalysisDataError("no bars for XYZ", "no_data")

    monkeypatch.setattr(service, "analyze_swings", failing)
    env = make_env(db, user_id)
    body = call(env, "detect_swings")
    assert body["ok"] is False
    assert body["error"]["message"] == "no bars for XYZ"
    assert body["error"]["hints"] == {"error_type": "no_data"}


def test_analysis_tools_have_no_numeric_defaults() -> None:
    # Parameters come from saved prefs; a tool signature must not hide one.
    for impl in analysis.TOOLS:
        for param in inspect.signature(impl).parameters.values():
            if param.name == "env":
                continue
            assert param.default is None, (impl.__name__, param.name)


# Drawing.


def test_draw_creates_agent_proposals_and_returns_hints(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    call(env, "get_chart_state")
    body = call(env, "draw_annotations", annotations=[_hline(240), _hline(220, _off_grid(220))])
    assert body["ok"]
    data = body["data"]
    assert len(data["created"]) == 1 and len(data["rejected"]) == 1
    assert data["rejected"][0]["hints"]["nearest_bar_times"]
    assert body["notes"] and "call(s) left" in body["notes"][0]
    event, payload = env.take_events()[0]
    assert event == "annotations" and payload["rejected"][0]["index"] == 1
    row = db.scalars(select(Annotation).where(Annotation.id == data["created"][0]["id"])).one()
    assert row.author == "agent" and row.status == "proposed"
    assert row.source == {
        "model": "chatgpt_plan/plan-alpha",
        "run_id": "run-1",
        "evidence": ["tr_1"],
    }


def test_draw_evidence_must_name_known_results(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    body = call(env, "draw_annotations", annotations=[_hline(240)], evidence=["tr_99"])
    assert body["ok"] is False


def test_draw_calls_are_bounded(db: Session, user_id: int) -> None:
    env = make_env(db, user_id, limits=TurnLimits(max_tool_calls=30, max_draw_calls=2))
    for _ in range(2):
        assert call(env, "draw_annotations", annotations=[_hline(240)])["ok"]
    third = call(env, "draw_annotations", annotations=[_hline(240)])
    assert third["ok"] is False and "limit" in third["error"]["message"]


def test_draw_rejects_bad_item_shapes(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    body = call(env, "draw_annotations", annotations=[{"tool": "place_order", "points": []}])
    assert body["ok"] is False
    assert body["error"]["message"].startswith("invalid arguments: annotations.0.tool")
    body = call(env, "draw_annotations", annotations=[], colour="red")
    assert body["ok"] is False and "unknown argument" in body["error"]["message"]
    assert env.store.get("tr_1") is not None and env.draw_calls == 0


def test_clear_agent_annotations(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    created = call(env, "draw_annotations", annotations=[_hline(240)])["data"]["created"]
    env.take_events()
    body = call(env, "clear_agent_annotations")
    assert body["ok"] and body["data"]["cleared"] == [created[0]["id"]]
    assert env.take_events()[0][0] == "chart_changed"


def test_screenshot_reports_vision_state(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    assert call(env, "get_chart_screenshot")["data"]["attached"] is False
    image = AttachedImage(content=b"x", mime_type="image/png", width=8, height=8)
    env = make_env(db, user_id, image=image, vision_allowed=False, vision_note="no vision")
    data = call(env, "get_chart_screenshot")["data"]
    assert data["attached"] is False and data["reason"] == "no vision"
    env = make_env(db, user_id, image=image, vision_allowed=True)
    assert call(env, "get_chart_screenshot")["data"]["attached"] is True


# Render.


def test_render_table_saves_a_block_and_emits_it(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    call(env, "get_ohlcv", bars=30)
    body = call(
        env,
        "render_table",
        spec={"title": "Bars", "result_id": "tr_1", "path": "bars", "columns": [{"key": "close"}]},
    )
    assert body["ok"], body
    event, payload = env.take_events()[0]
    assert event == "block" and payload == {
        "block_id": "blk1",
        "kind": "table",
        "html_url": "/api/chat/blocks/blk1",
    }
    record = env.saved_blocks[0]  # type: ignore[attr-defined]
    assert record.payload["rows"][-1][0]["value"] == BARS[-1]["close"]


def test_render_spec_errors_carry_hints(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    body = call(
        env,
        "render_table",
        spec={"title": "x", "result_id": "tr_7", "columns": [{"key": "close"}]},
    )
    assert body["ok"] is False and "known_result_ids" in body["error"]["hints"]


# Budget, stop and failure isolation.


def test_tool_call_budget(db: Session, user_id: int) -> None:
    env = make_env(db, user_id, limits=TurnLimits(max_tool_calls=2, max_draw_calls=4))
    assert call(env, "list_timeframes")["ok"]
    assert call(env, "list_timeframes")["ok"]
    refused = call(env, "list_timeframes")
    assert refused["ok"] is False and "budget" in refused["error"]["message"]
    assert len(env.store) == 2  # refusals are not stored results


def test_stopped_turn_refuses_tools(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    env.stop.set()
    body = call(env, "list_timeframes")
    assert body["ok"] is False and "stopped" in body["error"]["message"]


def test_unexpected_errors_are_hidden_and_stored(
    db: Session, user_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(env: ToolEnv) -> Any:
        raise RuntimeError("secret internals sk-should-not-leak")

    boom.__name__ = "list_timeframes"
    env = make_env(db, user_id)
    raw = asyncio.run(bind_tool(env, boom)())
    body = json.loads(raw)
    assert body["ok"] is False
    assert "internal error" in body["error"]["message"]
    assert "sk-should-not-leak" not in raw


def test_tool_needs_a_chart_target(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    env.symbol = ""
    body = call(env, "get_ohlcv")
    assert body["ok"] is False


# Review regressions: result kinds, compaction, ids, budget.


def test_every_tool_has_exactly_one_result_kind() -> None:
    from app.agents.tool_kinds import ACTION_TOOLS, DATA_TOOLS

    names = {impl.__name__ for impl in ALL_TOOLS}
    assert names == DATA_TOOLS | ACTION_TOOLS
    assert not DATA_TOOLS & ACTION_TOOLS
    for name in ("draw_annotations", "render_table", "render_chart", "render_dashboard"):
        assert name in ACTION_TOOLS


def test_draw_and_render_results_are_never_evidence(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    call(env, "get_chart_state")  # tr_1, data
    drawn = call(env, "draw_annotations", annotations=[_hline(240)])  # tr_2, action
    assert drawn["ok"] and drawn["result_id"] == "tr_2"
    assert env.evidence_ids() == ["tr_1"]
    # A drawing cannot cite another drawing as its evidence.
    again = call(env, "draw_annotations", annotations=[_hline(230)], evidence=["tr_2"])
    assert again["ok"] is False and "data results" in again["error"]["message"]
    # A table cannot be filled from the model's own drawing prices.
    table = call(
        env,
        "render_table",
        spec={
            "title": "Support",
            "result_id": "tr_2",
            "path": "created",
            "columns": [{"key": "id", "label": "Id"}],
        },
    )
    assert table["ok"] is False and "echoes your own input" in table["error"]["message"]


def test_fact_citing_a_draw_result_is_not_verified() -> None:
    from app.agents.brief import parse_brief

    text = "## Facts\n- Support 1234.5 [tr_5]\n- Close 1246.0 [tr_1]\n## Interpretation\nOk."
    parsed = parse_brief(text, {"tr_1"})  # tr_5 was a draw_annotations result
    assert [f["verified"] for f in parsed.facts] == [False, True]


def test_list_indicators_shows_every_name_to_the_model(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    body = call(env, "list_indicators")
    view = body["data"]
    assert "notes" not in body  # nothing was cut
    names = {n.strip() for group in view["by_category"].values() for n in group.split(",")}
    for name in ("ema", "sma", "rsi", "macd", "atr", "supertrend", "vwap"):
        assert name in names, name
    assert view["count"] == len(names)
    # The stored data keeps the full rows for a table.
    stored = env.store.get(body["result_id"])
    assert stored is not None and len(stored.data["indicators"]) >= view["count"]


def test_compact_keeps_the_head_of_lists_without_a_time_order() -> None:
    from app.agents.results import compact

    notes: list[str] = []
    view = compact({"bars": list(range(100)), "evidence": list(range(100))}, items=10, notes=notes)
    assert view["bars"] == list(range(90, 100))  # oldest first: keep the newest
    assert view["evidence"] == list(range(10))  # no time order: keep the first
    assert any("bars: showing the newest 10 of 100" in n for n in notes)
    assert any("evidence: showing the first 10 of 100" in n for n in notes)
    series = compact({"outputs": {"ema": list(range(50))}}, items=5)
    assert series["outputs"]["ema"] == list(range(45, 50))


def test_result_ids_continue_from_the_session_start(db: Session, user_id: int) -> None:
    env = make_env(db, user_id)
    env.store = ToolResultStore(start=7)
    first = call(env, "get_chart_state")
    assert first["result_id"] == "tr_8"
    # An id from an earlier answer (tr_2) is not in this answer's store.
    table = call(
        env,
        "render_table",
        spec={
            "title": "Old",
            "result_id": "tr_2",
            "path": "annotations",
            "columns": [{"key": "id", "label": "Id"}],
        },
    )
    assert table["ok"] is False and "earlier answers" in table["error"]["message"]


def test_invalid_arguments_count_against_the_budget(db: Session, user_id: int) -> None:
    env = make_env(db, user_id, limits=TurnLimits(max_tool_calls=2))
    impl = next(i for i in ALL_TOOLS if i.__name__ == "get_ohlcv")
    tool = bind_tool(env, impl)
    for _ in range(2):
        body = json.loads(asyncio.run(tool(bars="many")))
        assert body["ok"] is False and body.get("result_id")
    assert env.calls_made == 2
    refused = json.loads(asyncio.run(tool(bars="many")))
    assert "budget" in refused["error"]["message"] and "result_id" not in refused
