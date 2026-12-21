"""Build the Agno Agent for one Analyst turn.

One Agent per turn: the model is bound per turn (provider and slug can
change between turns, and the API key fallback swaps providers), and the
tools are bound to the turn's environment. Agno's session storage keeps the
conversation in data/agno.db, apart from the app database that Alembic owns
(docs/phase0-research.md b4), under a fixed user id.

Settings and why:

* ``stream=True`` and no ``output_schema``: ChatGPT plan models answer only
  streamed requests, and an output schema would turn streaming off;
* ``telemetry=False``: nothing leaves the machine except the model request;
* ``store_media=False``: a chart snapshot is never written into session
  storage;
* ``resolve_in_context=False``: the context JSON contains braces and dollar
  signs that Agno would otherwise try to fill as template variables;
* a small history window, and few replayed tool calls, so old tool results
  do not crowd out the current chart context;
* ``skills``: the approved skills as app.services.skills.loader.SafeSkills,
  built from the database (never from a folder on disk). Agno adds the
  skill tools itself (agent/_tools.py extends the tool list with
  ``skills.get_tools()``), and SafeSkills returns only
  ``get_skill_instructions`` and ``get_skill_reference``: Agno's
  ``get_skill_script``, which can start a subprocess, never reaches the
  model (checked again here before the agent is built).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Final

from agno.agent import Agent
from agno.db.sqlite import SqliteDb

from app.agents.instructions import build_instructions

AGENT_NAME: Final = "analyst"
ROLE: Final = "analyst"
# Every chat session belongs to the one local user; Agno would fall back to
# "default" without it (docs/phase0-research.md b4).
AGNO_USER_ID: Final = "copilot-local-user"
AGNO_DB_FILE: Final = "agno.db"
HISTORY_RUNS: Final = 4
HISTORY_TOOL_CALLS: Final = 8
DEFAULT_TOOL_CALL_LIMIT: Final = 30

_db_lock = threading.Lock()
_dbs: dict[str, SqliteDb] = {}


def agno_db(data_dir: Path) -> SqliteDb:
    """The shared SqliteDb for ``data_dir``/agno.db (tables are created lazily by Agno)."""
    path = str((data_dir / AGNO_DB_FILE).resolve())
    with _db_lock:
        db = _dbs.get(path)
        if db is None:
            data_dir.mkdir(parents=True, exist_ok=True)
            db = SqliteDb(db_file=path)
            _dbs[path] = db
        return db


def build_agent(
    *,
    model: Any,
    tools: Sequence[Callable[..., Any]],
    context_text: str,
    session_id: str,
    db: SqliteDb | None,
    tool_call_limit: int = DEFAULT_TOOL_CALL_LIMIT,
    teach_mode: bool = False,
    skills: Any = None,
    persona: Sequence[str] = (),
    answer_style: str | None = None,
) -> Agent:
    """The Analyst agent for one turn (``teach_mode`` adds the Teach mode section).

    ``persona`` is the chat persona's instruction parts (fenced section and
    safety precedence, app/services/personas/render.py), or empty.
    """
    if skills is not None:
        _check_skills(skills)
    return Agent(
        name=AGENT_NAME,
        model=model,
        tools=list(tools),
        instructions=build_instructions(teach_mode, persona, answer_style),
        additional_context=context_text,
        resolve_in_context=False,
        markdown=True,
        db=db,
        user_id=AGNO_USER_ID,
        session_id=session_id,
        add_history_to_context=db is not None,
        num_history_runs=HISTORY_RUNS,
        max_tool_calls_from_history=HISTORY_TOOL_CALLS,
        tool_call_limit=tool_call_limit,
        stream=True,
        stream_events=True,
        telemetry=False,
        store_media=False,
        add_datetime_to_context=True,
        timezone_identifier="Asia/Kolkata",
        skills=skills,
    )


def _check_skills(skills: Any) -> None:
    """Refuse a skills object that would give the model a script tool, or any unknown tool."""
    from app.services.skills.loader import SafeSkills, check_skill_tool_names

    if not isinstance(skills, SafeSkills):
        raise TypeError("the Analyst only takes skills loaded through SafeSkills")
    check_skill_tool_names([tool.name for tool in skills.get_tools()])
