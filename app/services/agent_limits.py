"""Limits of one Analyst turn and its context budgets (``app_settings`` key ``agent_limits``).

How many tool calls, drawing calls and model round trips a turn may use,
its wall-clock ceiling, and how many (estimated) tokens the approved
knowledge and the listed skills may take in the context. They were
constants (app/agents/env.py, app/agents/context.py); the defaults below are
those same values, so a fresh install behaves exactly as before.

Reads fall back to the defaults when the row is missing or no longer
validates, as every other settings group does, so a bad row can never stop
the chat; writes are validated, so a bad value never reaches the table.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.orm import Session

from app.agents.context import APPLIED_TOKEN_BUDGET, SKILLS_TOKEN_BUDGET
from app.agents.env import (
    DEFAULT_MAX_DRAW_CALLS,
    DEFAULT_MAX_MODEL_REQUESTS,
    DEFAULT_MAX_TOOL_CALLS,
    DEFAULT_TOOL_CALL_GRACE,
    DEFAULT_TURN_SECONDS,
    TurnLimits,
)
from app.db.repositories import settings as settings_repo

logger = logging.getLogger(__name__)

LIMITS_KEY: Final = "agent_limits"


class AgentLimits(BaseModel):
    """Per-turn limits of the Analyst and the token budgets of its context."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    max_tool_calls: int = Field(default=DEFAULT_MAX_TOOL_CALLS, ge=1, le=100)
    max_draw_calls: int = Field(default=DEFAULT_MAX_DRAW_CALLS, ge=1, le=20)
    # Each tool batch costs one model request, so this must stay above the
    # tool budget or a turn could never use its tools.
    max_model_requests: int = Field(default=DEFAULT_MAX_MODEL_REQUESTS, ge=2, le=200)
    tool_call_grace: int = Field(default=DEFAULT_TOOL_CALL_GRACE, ge=0, le=10)
    max_turn_seconds: int = Field(default=int(DEFAULT_TURN_SECONDS), ge=30, le=3600)
    # 0 turns the section off; the ceilings keep the context well inside
    # every supported model's window.
    knowledge_token_budget: int = Field(default=APPLIED_TOKEN_BUDGET, ge=0, le=8000)
    skills_token_budget: int = Field(default=SKILLS_TOKEN_BUDGET, ge=0, le=8000)

    @model_validator(mode="after")
    def _requests_cover_tools(self) -> AgentLimits:
        if self.max_model_requests <= self.max_tool_calls:
            raise ValueError("max_model_requests must be above max_tool_calls")
        return self

    def turn_limits(self) -> TurnLimits:
        return TurnLimits(
            max_tool_calls=self.max_tool_calls,
            max_draw_calls=self.max_draw_calls,
            max_model_requests=self.max_model_requests,
            tool_call_grace=self.tool_call_grace,
            max_turn_seconds=float(self.max_turn_seconds),
        )


def load_agent_limits(db: Session) -> AgentLimits:
    """The saved limits, or the defaults if none are saved or the row is invalid."""
    raw = settings_repo.get_value(db, LIMITS_KEY)
    if raw is None:
        return AgentLimits()
    try:
        return AgentLimits.model_validate(raw)
    except ValidationError:
        logger.warning("Stored setting %s is invalid; using the defaults", LIMITS_KEY)
        return AgentLimits()


def save_agent_limits(db: Session, changes: Mapping[str, Any]) -> AgentLimits:
    """Validate the changed fields over the current limits and store them (commits)."""
    current = load_agent_limits(db)
    merged = AgentLimits.model_validate({**current.model_dump(), **dict(changes)})
    settings_repo.set_value(db, LIMITS_KEY, merged.model_dump(mode="json"))
    db.commit()
    return merged


def reset_agent_limits(db: Session) -> AgentLimits:
    """Forget the saved limits (back to the defaults). Commits."""
    settings_repo.delete_value(db, LIMITS_KEY)
    db.commit()
    return AgentLimits()
