"""The Analyst's tools, bound to one turn's environment.

``ALL_TOOLS`` is the implementation list; :func:`build_tools` binds each to
the turn's :class:`~app.agents.env.ToolEnv` and checks the names against
the allow-list in app/agents/safety.py before the agent sees any of them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from app.agents import safety
from app.agents.env import ToolEnv, ToolImpl, bind_tool
from app.agents.tools import analysis, chart, corrections, images, indicators, market, render

ALL_TOOLS: tuple[ToolImpl, ...] = (
    *market.TOOLS,
    *indicators.TOOLS,
    *analysis.TOOLS,
    *chart.TOOLS,
    *render.TOOLS,
    *corrections.TOOLS,
    *images.TOOLS,
)


def tool_names() -> list[str]:
    return [impl.__name__ for impl in ALL_TOOLS]


def build_tools(env: ToolEnv) -> list[Callable[..., Awaitable[str]]]:
    """Every allowed tool bound to ``env``. Raises UnsafeToolError on a bad name."""
    safety.check_tool_names(tool_names())
    return [bind_tool(env, impl) for impl in ALL_TOOLS]
