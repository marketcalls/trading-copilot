"""Hand-built rows for the metrics tests: every value is chosen, nothing is random.

Times are given as aware UTC datetimes so the tests can place rows on
either side of IST midnight (18:30 UTC).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import (
    Annotation,
    AnnotationEvent,
    ChatMessage,
    ChatSession,
    Lesson,
    Proposal,
    Skill,
    SkillTestRun,
    SkillVersion,
    TurnMetric,
    User,
)


def utc(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def user(db: Session, name: str = "metrics-user") -> User:
    row = User(username=name, password_hash="not-a-real-hash")
    db.add(row)
    db.commit()
    return row


def session(db: Session, user_id: int, *, at: datetime | None = None) -> ChatSession:
    row = ChatSession(
        id=str(uuid.uuid4()),
        user_id=user_id,
        title="Chat",
        created_at=at or utc(2026, 12, 1),
        updated_at=at or utc(2026, 12, 1),
    )
    db.add(row)
    db.commit()
    return row


_SEQ = {"n": 0}


def analysis(
    db: Session,
    chat: ChatSession,
    *,
    at: datetime,
    provider: str | None = "openai_key",
    slug: str | None = "gpt-a",
    symbol: str = "RELIANCE",
    timeframe: str = "D",
    status: str = "complete",
    applied: dict[str, Any] | None = None,
    latency_ms: int | None = None,
    usage: dict[str, Any] | None = None,
    annotation_ids: list[str] | None = None,
    metric: dict[str, Any] | None = None,
    persona_id: Any = None,
    agent: str | None = None,
) -> ChatMessage:
    """An assistant answer, optionally with its turn_metrics row."""
    _SEQ["n"] += 1
    row = ChatMessage(
        id=str(uuid.uuid4()),
        session_id=chat.id,
        seq=_SEQ["n"],
        role="assistant",
        status=status,
        content="answer",
        model_provider=provider,
        model_slug=slug,
        chart_symbol=symbol,
        chart_exchange="NSE",
        chart_timeframe=timeframe,
        applied=applied,
        latency_ms=latency_ms,
        usage=usage,
        annotations={"created": annotation_ids or []},
        created_at=at,
        agent=agent,
    )
    if persona_id is not None and hasattr(ChatMessage, "persona_id"):
        row.persona_id = persona_id  # type: ignore[attr-defined]
    db.add(row)
    db.flush()
    if metric is not None:
        db.add(
            TurnMetric(
                message_id=row.id,
                proposed=metric.get("proposed", 0),
                accepted=metric.get("accepted", 0),
                rejected=metric.get("rejected", 0),
                edited=metric.get("edited", 0),
                edit_distance=metric.get("edit_distance"),
                lessons_created=metric.get("lessons_created", 0),
                created_at=at,
                updated_at=at,
            )
        )
    db.commit()
    return row


def drawing(
    db: Session,
    user_id: int,
    *,
    status: str,
    reasons: list[str | None] | None = None,
    at: datetime | None = None,
) -> Annotation:
    """An agent drawing in ``status``; each entry of ``reasons`` adds a human reject event."""
    when = at or utc(2026, 12, 1)
    row = Annotation(
        id=str(uuid.uuid4()),
        user_id=user_id,
        symbol="RELIANCE",
        exchange="NSE",
        timeframe="D",
        tool="hline",
        semantic="support",
        author="agent",
        status=status,
        points=[{"time": 1_700_000_000, "price": 100.0, "price_source": "tool"}],
        created_at=when,
        updated_at=when,
    )
    db.add(row)
    db.flush()
    for reason in reasons or []:
        db.add(
            AnnotationEvent(
                annotation_id=row.id, kind="rejected", actor="human", reason=reason, created_at=when
            )
        )
    db.commit()
    return row


def lesson(
    db: Session,
    user_id: int,
    *,
    at: datetime,
    chat: ChatSession | None = None,
    agent_message: ChatMessage | None = None,
    symbol: str = "RELIANCE",
    timeframe: str = "D",
) -> Lesson:
    row = Lesson(
        id=str(uuid.uuid4()),
        user_id=user_id,
        session_id=chat.id if chat else None,
        title="Lesson",
        symbol=symbol,
        exchange="NSE",
        timeframe=timeframe,
        agent_message_id=agent_message.id if agent_message else None,
        created_at=at,
        updated_at=at,
    )
    db.add(row)
    db.commit()
    return row


def proposal(
    db: Session,
    *,
    status: str,
    created: datetime,
    decided: datetime | None = None,
    kind: str = "memory",
    slug: str | None = "gpt-r",
    provider: str | None = "openai_key",
    scope: dict[str, Any] | None = None,
    edit_distance: float | None = None,
) -> Proposal:
    row = Proposal(
        id=str(uuid.uuid4()),
        kind=kind,
        title="A proposal",
        content={"memory": "text"},
        scope=scope or {"symbols": [], "exchanges": [], "timeframes": [], "task_tags": []},
        evidence={"lessons": [], "count": 0, "important": False},
        model_provider=provider,
        model_slug=slug,
        status=status,
        decided_at=decided,
        fingerprint=uuid.uuid4().hex,
        edit_distance=edit_distance,
        created_at=created,
    )
    db.add(row)
    db.commit()
    return row


def skill(db: Session, name: str, title: str, persona_scope: str | None = None) -> Skill:
    row = Skill(
        id=str(uuid.uuid4()),
        name=name,
        title=title,
        enabled=True,
        persona_scope=persona_scope,
        created_at=utc(2026, 12, 1),
        updated_at=utc(2026, 12, 1),
    )
    db.add(row)
    db.commit()
    return row


def skill_version(
    db: Session,
    parent: Skill,
    version: int,
    *,
    status: str = "testing",
    slug: str | None = "gpt-b",
    provider: str | None = "openai_key",
    triggers: dict[str, Any] | None = None,
) -> SkillVersion:
    row = SkillVersion(
        skill_id=parent.id,
        version=version,
        status=status,
        title=parent.title,
        description="desc",
        triggers=triggers or {"symbols": [], "timeframes": []},
        steps=["step"],
        tool_params={},
        body_markdown="body",
        source="agent",
        model_provider=provider,
        model_slug=slug,
        created_at=utc(2026, 12, 1),
    )
    db.add(row)
    db.commit()
    return row


def replay(
    db: Session,
    version: SkillVersion,
    *,
    finished: datetime,
    pass_rate: float | None,
    matched: int = 4,
    passed: int = 0,
    status: str = "finished",
) -> SkillTestRun:
    row = SkillTestRun(
        id=str(uuid.uuid4()),
        skill_version_id=version.id,
        status=status,
        lessons_total=matched,
        lessons_matched=matched,
        lessons_passed=passed,
        pass_rate=pass_rate,
        started_at=finished,
        finished_at=finished if status == "finished" else None,
    )
    db.add(row)
    db.commit()
    return row
