"""Which tools produce data and which only act or echo the model's input.

A ``data`` result is something the server measured or read: bars, indicator
values, the analysis tools' output, the chart state, a quote, the
catalogue. An ``action`` result reports what a tool did with arguments the
model chose (the prices of a proposed drawing, a rendered block's title, a
cleared id list). Only data results may back a verified Fact, serve as a
drawing's default evidence or fill a render block: otherwise a model could
type a number into draw_annotations and then cite that call as its source.

Every tool must be in exactly one set; tests/unit/test_agent_tools.py checks
that against the tool list, so a new tool cannot be forgotten.
"""

from __future__ import annotations

from typing import Final, Literal

ResultKind = Literal["data", "action"]

DATA_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "get_chart_state",
        "get_ohlcv",
        "get_quote",
        "search_symbol",
        "list_timeframes",
        "list_indicators",
        "describe_indicator",
        "compute_indicator",
        "detect_swings",
        "classify_trend",
        "detect_balance_zones",
        "top_down_summary",
    }
)

ACTION_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "draw_annotations",
        "clear_agent_annotations",
        "get_chart_screenshot",
        "add_indicator_to_chart",
        "remove_indicator",
        "create_custom_timeframe",
        "render_table",
        "render_chart",
        "render_dashboard",
        "revise_annotation",
        "confirm_annotation_prices",
        "record_lesson_note",
        # Image tools echo the model's own estimates (app/agents/tools/images.py).
        "get_attachment",
        "describe_image",
        "record_image_markings",
        "map_image_to_chart",
    }
)


def kind_of(tool: str) -> ResultKind:
    """The result kind of ``tool``; an unknown name is an action (never evidence)."""
    return "data" if tool in DATA_TOOLS else "action"
