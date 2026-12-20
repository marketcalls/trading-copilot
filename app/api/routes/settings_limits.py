"""Settings panels for limits, budgets and tolerances (app/api/routes/settings_panels.py).

Routes (all behind login; POSTs need the CSRF token, enforced app-wide):
    POST /settings/uploads          image upload limits (``upload_limits``), General tab
    POST /settings/lessons          lesson capture (``lesson_capture``), General tab
    POST /settings/agents           Analyst turn limits and context budgets
                                    (``agent_limits``), Agents tab
    POST /settings/replay           skill replay tolerance (``replay_tolerance``), Analysis tab
    POST /settings/{key}/reset      any panel of :data:`PANELS` (these four and the
                                    analysis preferences of settings_analysis.py)
                                    back to its defaults

The chart review panel (two models) is served by app/api/routes/settings.py,
including its reset (registered first, so it wins over the pattern here).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Final

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.api.deps import get_current_user, get_db
from app.api.routes.settings_analysis import ANALYSIS
from app.api.routes.settings_panels import (
    NO_STORE,
    Panel,
    group_by_tab,
    reset_key,
    reset_panel,
    save_panel,
)
from app.db.models import User
from app.services import agent_limits
from app.services.attachments.limits import LIMITS_KEY, UploadLimits, load_limits, save_limits
from app.services.lessons.settings import (
    CAPTURE_KEY,
    LessonCaptureSettings,
    load_capture_settings,
    save_capture_settings,
)
from app.services.skills import replay

logger = logging.getLogger(__name__)

router = APIRouter()


# Replay tolerance: the service stores a plain dict and validates by hand
# (replay.parse_tolerance); this model only gives the form its bounds.
class ReplayToleranceForm(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    price_atr: float = Field(
        default=replay.DEFAULT_TOLERANCE.price_atr, gt=0, le=replay.MAX_PRICE_ATR
    )
    time_bars: int = Field(
        default=replay.DEFAULT_TOLERANCE.time_bars, ge=0, le=replay.MAX_TIME_BARS
    )


def _load_replay(db: Session) -> ReplayToleranceForm:
    tol = replay.load_tolerance(db)
    return ReplayToleranceForm(price_atr=tol.price_atr, time_bars=tol.time_bars)


def _save_replay(db: Session, changes: Mapping[str, Any]) -> ReplayToleranceForm:
    current = _load_replay(db).model_dump()
    checked = ReplayToleranceForm.model_validate({**current, **dict(changes)})
    replay.save_tolerance(db, checked.model_dump())
    return checked


UPLOADS = Panel(
    key="uploads",
    title="Image uploads",
    intro="Limits of images attached in the chat. The server checks every image against "
    "them; the composer mirrors them so a file that is too large is refused before it "
    "is sent.",
    action="/settings/uploads",
    model=UploadLimits,
    fields=(
        ("max_file_mb", "Largest image (MB)", "One file, as uploaded."),
        ("max_files_per_message", "Images per message", "Each image is sent to the model."),
        ("max_total_mb", "All images of one message (MB)", "Their sizes added up."),
        ("max_pixels", "Largest image (pixels)", "Width times height; guards against bombs."),
        ("llm_max_side", "Model copy, longest side (px)", "Larger images are scaled down."),
        ("thumb_max_side", "Thumbnail, longest side (px)", "The preview in the chat."),
        ("llm_jpeg_quality", "Model copy JPEG quality", "For photos; PNG stays PNG."),
        ("orphan_hours", "Keep unsent uploads (hours)", "Then the cleanup removes them."),
        ("max_unsent_mb", "Unsent uploads in all (MB)", "Uploads waiting to be sent."),
    ),
    load=load_limits,
    save=save_limits,
    reset=reset_key(LIMITS_KEY),
)

LESSONS = Panel(
    key="lessons",
    title="Lesson capture",
    intro="How corrections, chat explanations and Teach mode notes are grouped into lessons.",
    action="/settings/lessons",
    model=LessonCaptureSettings,
    fields=(
        ("window_seconds", "Grouping window (seconds)", "Corrections of one drawing join."),
        ("group_by_agent_message", "Group by agent answer", "Drawings of one answer share one."),
        (
            "explanation_window_seconds",
            "Explanation window (seconds)",
            "A message this close to a correction can explain it.",
        ),
        ("teach_window_seconds", "Teach mode window (seconds)", "Extends a concept being taught."),
        ("capture_accepts", "Capture accepts", "An accept confirms the agent was right."),
        ("max_explanation_chars", "Longest explanation (characters)", "Longer text is cut."),
    ),
    load=load_capture_settings,
    save=save_capture_settings,
    reset=reset_key(CAPTURE_KEY),
)

AGENTS = Panel(
    key="agents",
    # The Research agent's turns run under the same ceilings (runner.py), so
    # the panel names both agents rather than misdescribing what it controls.
    title="Analyst and Research limits",
    intro="Ceilings of one chat answer, by the Analyst or the Research agent, and the "
    "size of the knowledge it is given. Drawing calls apply to the Analyst only (Research "
    "never draws). A turn that reaches a limit ends with a note saying which; the context "
    "budgets are estimated tokens (about 4 characters each). 0 leaves that section out.",
    action="/settings/agents",
    model=agent_limits.AgentLimits,
    fields=(
        ("max_tool_calls", "Tool calls per answer", "Data, analysis and drawing tools together."),
        ("max_draw_calls", "Drawing calls per answer", "Each call may draw several items."),
        (
            "max_model_requests",
            "Model requests per answer",
            "Round trips to the model; must be above the tool calls.",
        ),
        (
            "tool_call_grace",
            "Refused calls before the answer ends",
            "Calls the model may still try after the budget is spent.",
        ),
        ("max_turn_seconds", "Longest answer (seconds)", "Wall-clock ceiling of one answer."),
        (
            "knowledge_token_budget",
            "Applied knowledge budget (tokens)",
            "Approved memories, best practices and preferences.",
        ),
        ("skills_token_budget", "Skills budget (tokens)", "Approved skills listed for the turn."),
    ),
    load=agent_limits.load_agent_limits,
    save=agent_limits.save_agent_limits,
    reset=agent_limits.reset_agent_limits,
    tab="agents",
    sections=(
        (
            "Per answer",
            (
                "max_tool_calls",
                "max_draw_calls",
                "max_model_requests",
                "tool_call_grace",
                "max_turn_seconds",
            ),
        ),
        ("Context budgets", ("knowledge_token_budget", "skills_token_budget")),
    ),
)

REPLAY = Panel(
    key="replay",
    title="Skill replay tolerance",
    intro="How close a skill's replayed drawing must come to the drawing in a lesson to "
    "count as a match. Later test runs use the new values; earlier runs keep the "
    "tolerance they were judged with.",
    action="/settings/replay",
    model=ReplayToleranceForm,
    fields=(
        ("price_atr", "Price tolerance (ATR)", "Distance in multiples of the ATR at the anchor."),
        ("time_bars", "Time tolerance (bars)", "Anchors this many bars apart still match."),
    ),
    load=_load_replay,
    save=_save_replay,
    reset=reset_key(replay.TOLERANCE_KEY),
    tab="analysis",
)

PANELS: Final[tuple[Panel, ...]] = (UPLOADS, LESSONS, ANALYSIS, REPLAY, AGENTS)
PANELS_BY_KEY: Final[dict[str, Panel]] = {p.key: p for p in PANELS}


def panels_context(db: Session) -> dict[str, Any]:
    """Every panel for the full settings page, grouped by tab."""
    return group_by_tab(db, PANELS)


# Routes.


@router.post("/settings/uploads")
async def save_uploads(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Save the image upload limits (validated as a whole)."""
    return await save_panel(request, db, UPLOADS)


@router.post("/settings/lessons")
async def save_lessons(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Save the lesson capture settings (validated as a whole)."""
    return await save_panel(request, db, LESSONS)


@router.post("/settings/agents")
async def save_agents(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Save the Analyst turn limits and context budgets (validated as a whole)."""
    return await save_panel(request, db, AGENTS)


@router.post("/settings/replay")
async def save_replay(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Save the skill replay tolerance (validated as a whole)."""
    return await save_panel(request, db, REPLAY)


@router.post("/settings/{key}/reset")
def reset_settings_panel(
    key: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Reset one panel of this module to its defaults (404 for any other key)."""
    panel = PANELS_BY_KEY.get(key)
    if panel is None:
        return Response("Unknown settings group.", status_code=404, headers=NO_STORE)
    return reset_panel(request, db, panel)
