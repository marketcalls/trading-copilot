"""Lesson capture preferences (``app_settings`` key ``lesson_capture``).

How close in time two corrections must be to count as one lesson is a
judgement call, so it is a saved preference with bounds, not a constant.
Reads fall back to the defaults when the row is missing or no longer
validates, like the chart tolerances.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from app.db.repositories import settings as settings_repo

logger = logging.getLogger(__name__)

CAPTURE_KEY: Final = "lesson_capture"


class LessonCaptureSettings(BaseModel):
    """Grouping and explanation rules of automatic lesson capture."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    # Corrections of the same annotation within this window extend one lesson.
    window_seconds: int = Field(default=900, ge=10, le=7 * 86400)
    # Corrections of drawings proposed by the same agent answer, within the
    # window, also share a lesson (the user reviewing one answer).
    group_by_agent_message: bool = True
    # A user chat message this long after (or before) a correction is read
    # as its explanation, when it looks like one.
    explanation_window_seconds: int = Field(default=600, ge=10, le=86400)
    # Teach mode: user messages within this window of the last taught
    # concept extend it instead of opening a new lesson.
    teach_window_seconds: int = Field(default=1800, ge=10, le=7 * 86400)
    # Whether a plain accept is captured (it confirms the agent was right).
    capture_accepts: bool = True
    max_explanation_chars: int = Field(default=4000, ge=200, le=20_000)


def load_capture_settings(db: Session) -> LessonCaptureSettings:
    raw = settings_repo.get_value(db, CAPTURE_KEY)
    if raw is None:
        return LessonCaptureSettings()
    try:
        return LessonCaptureSettings.model_validate(raw)
    except ValidationError:
        logger.warning("Stored setting %s is invalid; using the defaults", CAPTURE_KEY)
        return LessonCaptureSettings()


def save_capture_settings(db: Session, changes: Mapping[str, Any]) -> LessonCaptureSettings:
    """Validate and store changed fields (raises pydantic ValidationError)."""
    current = load_capture_settings(db)
    merged = LessonCaptureSettings.model_validate({**current.model_dump(), **dict(changes)})
    settings_repo.set_value(db, CAPTURE_KEY, merged.model_dump(mode="json"))
    db.commit()
    return merged
