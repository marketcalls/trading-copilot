"""Tool allow-list: the agent gets these tools and nothing else.

"The agent never places orders" is enforced in code at three layers:

1. The OpenAlgo gateway only exposes data methods (app/adapters/openalgo/
   gateway.py, its own allow-list and tests).
2. Every tool handed to the Agno agent must be named in ``ALLOWED_TOOLS``;
   :func:`check_tool_names` refuses the whole tool set otherwise, before the
   agent is built.
3. No allowed name, and no gateway method, may look like a trading action
   (``FORBIDDEN_WORDS``); tests/unit/test_safety*.py fails if one does.

Adding a tool therefore means adding its name here, where a reviewer sees it.

The Reflection agent (Phase 7) has its own list, ``REFLECTION_TOOLS``: it
reads lessons and existing knowledge and files proposals, nothing else. The
two lists are disjoint (tests/unit/test_reflection_safety*.py), so the
Analyst can never file a proposal and the Reflection agent can never touch
the chart, market data or anything that looks like an order.

The Skill-builder agent (Phase 8) has its own list too,
``SKILL_BUILDER_TOOLS``: it reads lessons, knowledge and skills, drafts
skill versions and replays them (deterministic, no model). It shares the
reading tools with the Reflection agent but has no chart, market data,
drawing, memory-write, proposal or order tool, and nothing in it can run a
script (tests/unit/test_skill_builder_tools*.py).

The Research agent (Phase 9) has its own list, ``RESEARCH_TOOLS``: read-only
market data only (bars, quotes for one or several instruments, symbol
search and reference data, expiry dates, indicators from the catalogue, the
deterministic analysis tools, a comparison computed by the server) and the
render tools. It has no chart, drawing, custom timeframe, indicator
pinning, memory, proposal, skill or order tool, and every gateway method
behind it is on the gateway's read-only list
(tests/unit/test_research_safety.py).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

ALLOWED_TOOLS: Final[frozenset[str]] = frozenset(
    {
        # Market data (read-only).
        "list_timeframes",
        "create_custom_timeframe",
        "get_ohlcv",
        "search_symbol",
        "get_quote",
        "get_current_month",
        # Indicators from the SDK catalogue.
        "list_indicators",
        "describe_indicator",
        "compute_indicator",
        "add_indicator_to_chart",
        "remove_indicator",
        # Deterministic analysis.
        "detect_swings",
        "classify_trend",
        "detect_balance_zones",
        "top_down_summary",
        # Chart: read the state, propose drawings, clear own proposals.
        "get_chart_state",
        "draw_annotations",
        "clear_agent_annotations",
        "get_chart_screenshot",
        # Rich output built from stored tool results.
        "render_table",
        "render_chart",
        "render_dashboard",
        # Corrections by chat and Teach mode notes (Phase 6).
        "revise_annotation",
        "confirm_annotation_prices",
        "record_lesson_note",
        # Image attachments: metadata, the agent's reading, mapping to the chart.
        "get_attachment",
        "describe_image",
        "record_image_markings",
        "map_image_to_chart",
    }
)

# The Reflection agent's tools: read lessons and approved knowledge, file
# proposals for the user to approve. No chart, market or drawing tool.
REFLECTION_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "list_lessons",
        "get_lesson",
        "list_existing_knowledge",
        "propose_memory",
        "propose_best_practice",
        "propose_preference_change",
        "propose_skill_draft",
    }
)

# The Skill-builder agent's tools: read lessons, knowledge and skills, draft
# skill versions (inactive until approved) and replay them. No chart, market,
# drawing, memory-write or script tool.
SKILL_BUILDER_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "list_lessons",
        "get_lesson",
        "list_existing_knowledge",
        "list_skills",
        "get_skill",
        "list_skill_drafts",
        "draft_skill",
        "propose_skill_edit",
        "run_replay",
    }
)

# The Research agent's tools: read-only market data across instruments and
# the render tools. No chart, drawing, timeframe-saving, memory or order tool.
RESEARCH_TOOLS: Final[frozenset[str]] = frozenset(
    {
        # Shared read-only data tools of the Analyst.
        "list_timeframes",
        "get_ohlcv",
        "search_symbol",
        "get_quote",
        "get_current_month",
        "list_indicators",
        "describe_indicator",
        "compute_indicator",
        "detect_swings",
        "classify_trend",
        "detect_balance_zones",
        "top_down_summary",
        "render_table",
        "render_chart",
        "render_dashboard",
        # Its own: several instruments at once, reference data, expiries.
        "compare_symbols",
        "get_quotes",
        "get_symbol_info",
        "get_expiry_dates",
    }
)

# Words that name a trading action or account data. Matched on whole
# underscore- or case-separated words, so "get_quote" passes and
# "place_order" or "getPositions" do not.
FORBIDDEN_WORDS: Final[frozenset[str]] = frozenset(
    {
        "order",
        "orders",
        "position",
        "positions",
        "holding",
        "holdings",
        "fund",
        "funds",
        "margin",
        "margins",
        "account",
        "accounts",
        "trade",
        "trades",
        "tradebook",
        "orderbook",
        "positionbook",
        "basket",
        "buy",
        "sell",
        "place",
        "modify",
        "cancel",
        "squareoff",
        "square",
        "exit",
        "gtt",
        "pnl",
        "withdraw",
        "deposit",
        "transfer",
        "broker",
        "login",
        "credential",
        "credentials",
        "token",
        "secret",
        "password",
    }
)

_WORD_SPLIT: Final = re.compile(r"[^a-z0-9]+")
_CAMEL: Final = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


class UnsafeToolError(RuntimeError):
    """A tool outside the allow-list, or one that looks like a trading action."""


def words(name: str) -> list[str]:
    """Lower-case words of a snake_case, kebab-case or camelCase name."""
    spaced = _CAMEL.sub("_", name)
    return [w for w in _WORD_SPLIT.split(spaced.lower()) if w]


def looks_like_trading(name: str) -> bool:
    """True when ``name`` contains a forbidden word (or one glued into it)."""
    parts = words(name)
    if any(part in FORBIDDEN_WORDS for part in parts):
        return True
    # Catch glued words too ("placeorder", "getfunds").
    joined = "".join(parts)
    return any(word in joined for word in FORBIDDEN_WORDS if len(word) >= 5)


def check_tool_names(names: Iterable[str], allowed: frozenset[str] = ALLOWED_TOOLS) -> list[str]:
    """The names, if every one is in ``allowed`` and none looks like trading; raises otherwise."""
    checked: list[str] = []
    for name in names:
        if name not in allowed:
            raise UnsafeToolError(f"tool {name!r} is not on the allow-list")
        if looks_like_trading(name):
            raise UnsafeToolError(f"tool {name!r} looks like a trading action")
        checked.append(name)
    if len(set(checked)) != len(checked):
        raise UnsafeToolError("duplicate tool names")
    return checked


def check_reflection_tool_names(names: Iterable[str]) -> list[str]:
    """Like :func:`check_tool_names`, against the Reflection agent's own list."""
    return check_tool_names(names, REFLECTION_TOOLS)


def check_skill_builder_tool_names(names: Iterable[str]) -> list[str]:
    """Like :func:`check_tool_names`, against the Skill-builder agent's own list."""
    return check_tool_names(names, SKILL_BUILDER_TOOLS)


def check_research_tool_names(names: Iterable[str]) -> list[str]:
    """Like :func:`check_tool_names`, against the Research agent's own list."""
    return check_tool_names(names, RESEARCH_TOOLS)
