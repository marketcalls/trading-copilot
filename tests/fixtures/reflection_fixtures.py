"""Lessons and a stub learning backend for the Reflection agent's tests.

Lesson text here is made up; nothing in it is a real key or account.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.agents.tools.reflection_tools import ProposalDraft, ProposalResult, ReflectionEnv
from app.db.models.lesson import Lesson, LessonItem
from app.db.models.user import User
from app.db.repositories import users as users_repo

BASE_TIME = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def make_user(db: Session, username: str = "admin") -> User:
    user = users_repo.create(db, username, "not-a-real-hash")
    db.commit()
    return user


def make_lesson(
    db: Session,
    user_id: int,
    *,
    title: str,
    explanation: str | None = None,
    note: str | None = None,
    reject_reason: str | None = None,
    important: bool = False,
    symbol: str = "RELIANCE",
    exchange: str = "NSE",
    timeframe: str = "W",
    status: str = "open",
    days: int = 0,
) -> str:
    """One lesson (optionally with a note item and a reject item); returns its id."""
    at = BASE_TIME + timedelta(days=days)
    lesson = Lesson(
        id=str(uuid.uuid4()),
        user_id=user_id,
        title=title,
        status=status,
        important=important,
        teach=note is not None,
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
        explanation=explanation,
        created_at=at,
        updated_at=at,
    )
    db.add(lesson)
    db.flush()
    if note is not None:
        db.add(
            LessonItem(
                lesson_id=lesson.id, kind="note", after={"text": note}, reason=note, created_at=at
            )
        )
    if reject_reason is not None:
        db.add(LessonItem(lesson_id=lesson.id, kind="reject", reason=reject_reason, created_at=at))
    db.commit()
    return lesson.id


def balance_lessons(db: Session, user_id: int) -> list[str]:
    """Three lessons that teach the same weekly balance zone rule, plus one about EMAs."""
    return [
        make_lesson(
            db,
            user_id,
            title="Balance zone needs more touches",
            explanation="I only mark a balance zone after at least 3 touches on both edges.",
            days=0,
        ),
        make_lesson(
            db,
            user_id,
            title="Weekly balance on TCS",
            explanation="Three touches on the top and the bottom before it counts as balance.",
            symbol="TCS",
            days=1,
        ),
        make_lesson(
            db,
            user_id,
            title="Too early to call balance",
            reject_reason="only two touches on the lower edge, not a balance zone yet",
            days=2,
        ),
        make_lesson(
            db,
            user_id,
            title="Daily EMAs",
            note="I always use the 20 and 50 EMA on the daily chart.",
            timeframe="D",
            days=3,
        ),
    ]


@dataclass
class StubBackend:
    """Records drafts; answers created, or a scripted duplicate/suppressed status."""

    drafts: list[ProposalDraft] = field(default_factory=list)
    status_for: dict[str, str] = field(default_factory=dict)
    knowledge: dict[str, Any] = field(default_factory=dict)

    def create_proposal(self, db: Session, draft: ProposalDraft) -> ProposalResult:
        status = self.status_for.get(draft.title, "created")
        if status != "created":
            return ProposalResult(status=status, proposal_id="p-old", reason="not useful")  # type: ignore[arg-type]
        self.drafts.append(draft)
        return ProposalResult(status="created", proposal_id=f"p-{len(self.drafts)}")

    def existing_knowledge(self, db: Session, user_id: int) -> dict[str, Any]:
        return dict(self.knowledge) or {
            "memories": [],
            "best_practices": [],
            "pending_proposals": [],
            "rejected": [],
        }


def make_env(db: Session, user_id: int, backend: Any = None, **kwargs: Any) -> ReflectionEnv:
    return ReflectionEnv(
        db=db,
        user_id=user_id,
        run_id=None,
        backend=backend or StubBackend(),
        model_provider="chatgpt_plan",
        model_slug="plan-alpha",
        **kwargs,
    )
