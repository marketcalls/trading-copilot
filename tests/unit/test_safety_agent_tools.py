"""The Analyst can never trade: tool and gateway names are pinned and checked.

If anyone adds a tool or gateway method whose name looks like an order,
position, funds or account action, these tests fail.
"""

from __future__ import annotations

import inspect

import pytest

from app.adapters.openalgo import gateway
from app.agents import safety
from app.agents.tools import ALL_TOOLS, tool_names

EXPECTED_TOOLS = {
    "list_timeframes",
    "create_custom_timeframe",
    "get_ohlcv",
    "search_symbol",
    "get_quote",
    "get_current_month",
    "list_indicators",
    "describe_indicator",
    "compute_indicator",
    "add_indicator_to_chart",
    "remove_indicator",
    "detect_swings",
    "classify_trend",
    "detect_balance_zones",
    "top_down_summary",
    "get_chart_state",
    "draw_annotations",
    "clear_agent_annotations",
    "get_chart_screenshot",
    "render_table",
    "render_chart",
    "render_dashboard",
    "revise_annotation",
    "confirm_annotation_prices",
    "record_lesson_note",
    "get_attachment",
    "describe_image",
    "record_image_markings",
    "map_image_to_chart",
}


def test_allow_list_is_pinned() -> None:
    assert set(safety.ALLOWED_TOOLS) == EXPECTED_TOOLS


def test_every_built_tool_is_allowed_and_none_looks_like_trading() -> None:
    names = tool_names()
    assert set(names) == EXPECTED_TOOLS
    assert len(names) == len(set(names))
    for name in names:
        assert not safety.looks_like_trading(name), name
    assert safety.check_tool_names(names) == names


def test_no_allowed_name_looks_like_trading() -> None:
    offenders = [n for n in safety.ALLOWED_TOOLS if safety.looks_like_trading(n)]
    assert offenders == []


def test_gateway_methods_never_look_like_trading() -> None:
    for name in gateway.ALLOWED_METHODS | gateway.PUBLIC_DATA_METHODS:
        assert not safety.looks_like_trading(name), name
    public = {
        name
        for name, member in inspect.getmembers(gateway.DataGateway)
        if not name.startswith("_") and callable(member)
    }
    for name in public:
        assert not safety.looks_like_trading(name), name


@pytest.mark.parametrize(
    "name",
    [
        "place_order",
        "placeorder",
        "getPositions",
        "get_funds",
        "modify-order",
        "cancel_all_orders",
        "close_position",
        "orderbook",
        "tradebook",
        "holdings",
        "account_info",
        "square_off",
        "smart_order",
        "basket_order",
        "get_margin",
        "exit_all",
        "buy",
        "SellStock",
    ],
)
def test_order_like_names_are_detected(name: str) -> None:
    assert safety.looks_like_trading(name)
    with pytest.raises(safety.UnsafeToolError):
        safety.check_tool_names([name])


@pytest.mark.parametrize(
    "name",
    ["get_quote", "search_symbol", "get_ohlcv", "detect_balance_zones", "render_dashboard"],
)
def test_data_names_pass(name: str) -> None:
    assert not safety.looks_like_trading(name)


def test_unknown_and_duplicate_names_are_refused() -> None:
    with pytest.raises(safety.UnsafeToolError, match="allow-list"):
        safety.check_tool_names(["get_quote", "fetch_everything"])
    with pytest.raises(safety.UnsafeToolError, match="duplicate"):
        safety.check_tool_names(["get_quote", "get_quote"])


def test_tool_functions_have_docstrings_for_the_model() -> None:
    for impl in ALL_TOOLS:
        assert inspect.getdoc(impl), impl.__name__
