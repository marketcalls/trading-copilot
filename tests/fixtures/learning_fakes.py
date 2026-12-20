"""Builders for knowledge-layer tests: lessons, a memory store on a temp Agno db, proposals.

Everything is written straight to the test databases (no model, no
network). The memory store is the real Agno MemoryManager on a throwaway
SqliteDb file, so tests exercise the same API the app uses.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from agno.db.sqlite import SqliteDb
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import Lesson
from app.db.repositories import users as users_repo
from app.services.learning import proposals
from app.services.learning.memory_store import MemoryStore

TEST_AGNO_USER = "copilot-local-user"


def make_user(db: Session, name: str = "admin") -> int:
    user = users_repo.create(db, name, "not-a-real-hash")
    db.commit()
    return user.id


def make_lesson(
    db: Session,
    user_id: int,
    title: str = "Balance zone needs three touches",
    *,
    important: bool = False,
    symbol: str | None = "RELIANCE",
    exchange: str | None = "NSE",
    timeframe: str | None = "W",
    explanation: str | None = "Only mark a balance zone after three touches on both edges.",
) -> str:
    now = utcnow()
    row = Lesson(
        id=str(uuid.uuid4()),
        user_id=user_id,
        title=title,
        status="open",
        important=important,
        teach=False,
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
        explanation=explanation,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.commit()
    return row.id


def make_lessons(db: Session, user_id: int, count: int, **kwargs: Any) -> list[str]:
    return [make_lesson(db, user_id, f"Lesson {i + 1}", **kwargs) for i in range(count)]


def evidence(*lesson_ids: str, quote: str = "three touches on both edges") -> list[dict[str, Any]]:
    return [{"lesson_id": lesson_id, "quote": quote} for lesson_id in lesson_ids]


def memory_store(tmp_path: Path) -> MemoryStore:
    """The real Agno MemoryManager on a temp SqliteDb, with the app's fixed user id."""
    return MemoryStore(SqliteDb(db_file=str(tmp_path / "agno-test.db")), user_id=TEST_AGNO_USER)


def propose_best_practice(
    db: Session,
    lesson_ids: list[str],
    *,
    title: str = "Weekly balance zones",
    rules: list[str] | None = None,
    scope: dict[str, Any] | None = None,
) -> proposals.CreateResult:
    return proposals.create(
        db,
        "best_practice",
        title=title,
        content={
            "body": "How the user marks balance zones on the weekly chart.",
            "rules": rules
            or ["Mark a balance zone only after at least 3 touches on both edges on the weekly."],
        },
        scope=scope if scope is not None else {"timeframes": ["W"], "task_tags": ["balance_zone"]},
        evidence=evidence(*lesson_ids),
        rationale="Seen in several lessons.",
        confidence="high",
        model_provider="plan",
        model_slug="plan-alpha",
    )


def propose_memory(
    db: Session,
    lesson_ids: list[str],
    *,
    text: str = "Uses 20/50 EMA on the daily chart",
    scope: dict[str, Any] | None = None,
) -> proposals.CreateResult:
    return proposals.create(
        db,
        "memory",
        title="20/50 EMA on daily",
        content={"memory": text, "topics": ["indicators"]},
        scope=scope,
        evidence=evidence(*lesson_ids, quote="I always use the 20 and 50 EMA"),
        rationale="The user said so.",
        confidence=0.8,
        model_provider="plan",
        model_slug="plan-alpha",
    )
