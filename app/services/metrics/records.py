"""Load the stored rows the dashboard aggregates, filtered, as plain records.

The aggregations in ``aggregate.py`` are pure functions over these records,
so they are tested on hand-built lists and the SQL stays in one place.

Sources (nothing is estimated or invented):

* analyses: complete assistant chat messages (``chat_messages``) written by
  the Analyst (for the dashboard also an answer that ended in an error or
  was stopped after it proposed drawings: those drawings are on the chart
  and reviewed like any other, so their reviews count; the answer itself is
  not counted as an analysis, see ``AnalysisRecord.complete``), with their
  ``turn_metrics`` row (review counters and per-drawing edit distances),
  model, latency, token usage, ``applied``
  record and persona. ``chat_messages.agent`` (migration 0011) says which
  agent wrote an answer: Research, Skill-builder and Reflection answers are
  not analyses and are left out, so they cannot inflate the Analyses count
  or the Analyst model's latency and token averages. Rows from before 0011
  have no agent; for them the ReflectionRun link still excludes chat
  reflections.
* research answers: complete Research agent answers, counted per model on
  their own (``load_research_answers``).
* rejections: agent drawings of those analyses that stand rejected now,
  with the reason of their last human reject event (``annotation_events``).
* lessons: ``lessons`` rows, linked to their chat session and the agent
  answer they correct.
* proposals: ``proposals`` with their decision and the Reflection model.
* replays: finished ``skill_test_runs`` with their skill version.

Personas arrive in migration 0011 (``persona_id`` on chat messages). The
column is read with ``getattr`` so this module also works on a database
that does not have it yet: then no analysis has a persona, and a persona
filter matches nothing rather than everything.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.core.markets import normalise_tf_code
from app.db.models import (
    Annotation,
    AnnotationEvent,
    ChatMessage,
    Lesson,
    Proposal,
    ReflectionRun,
    Skill,
    SkillTestRun,
    SkillVersion,
    TurnMetric,
)
from app.services.metrics.buckets import utc_bounds
from app.services.metrics.filters import MetricsFilter

# Rejection reasons longer than this are cut for grouping and display.
MAX_REASON_CHARS: Final = 160
# The database is local and single-user, but a runaway history must still
# not load without bound into one page request.
MAX_ROWS: Final = 50_000


@dataclass(frozen=True)
class EditSize:
    """One edited drawing: bars moved (summed over its edits) and the largest move in ATR."""

    bars: int
    atr: float | None


@dataclass(frozen=True)
class AnalysisRecord:
    id: str
    session_id: str
    created_at: datetime
    provider: str | None = None
    slug: str | None = None
    symbol: str | None = None
    timeframe: str | None = None
    persona_id: str | None = None
    latency_ms: int | None = None
    total_tokens: int | None = None
    applied: Mapping[str, Any] = field(default_factory=dict)
    proposed: int = 0
    accepted: int = 0
    rejected: int = 0
    edited: int = 0
    edits: tuple[EditSize, ...] = ()
    annotation_ids: tuple[str, ...] = ()
    # False for an answer that ended in an error (or was stopped) after it
    # proposed drawings: its reviews count, the answer is not an analysis.
    complete: bool = True


@dataclass(frozen=True)
class RejectionRecord:
    annotation_id: str
    message_id: str
    reason: str | None
    rejected_at: datetime


@dataclass(frozen=True)
class LessonRecord:
    id: str
    session_id: str | None
    created_at: datetime


@dataclass(frozen=True)
class ProposalRecord:
    id: str
    kind: str
    status: str
    created_at: datetime
    decided_at: datetime | None
    provider: str | None
    slug: str | None
    edit_distance: float | None = None


@dataclass(frozen=True)
class ReplayRecord:
    run_id: str
    skill_id: str
    skill_name: str
    skill_title: str
    version: int
    version_status: str
    provider: str | None
    slug: str | None
    pass_rate: float | None
    lessons_matched: int
    lessons_passed: int
    finished_at: datetime


def _int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


def total_tokens(usage: Any) -> int | None:
    """Total tokens of a stored usage record; input plus output when no total was given."""
    if not isinstance(usage, Mapping):
        return None
    total = _int(usage.get("total_tokens"))
    if total is not None:
        return total
    parts = [_int(usage.get("input_tokens")), _int(usage.get("output_tokens"))]
    known = [p for p in parts if p is not None]
    return sum(known) if known else None


def edit_sizes(edit_distance: Any) -> tuple[EditSize, ...]:
    """Per edited drawing sizes from ``turn_metrics.edit_distance`` ({id: {bars, atr}})."""
    if not isinstance(edit_distance, Mapping):
        return ()
    out: list[EditSize] = []
    for key in sorted(edit_distance):
        entry = edit_distance[key]
        if not isinstance(entry, Mapping):
            continue
        bars = _int(entry.get("bars"))
        atr = _number(entry.get("atr"))
        out.append(EditSize(bars=abs(bars) if bars is not None else 0, atr=atr))
    return tuple(out)


def created_annotation_ids(annotations: Any) -> tuple[str, ...]:
    created = annotations.get("created") if isinstance(annotations, Mapping) else None
    return tuple(str(i) for i in created or [] if isinstance(i, str))


def persona_of(row: Any) -> str | None:
    value = getattr(row, "persona_id", None)
    return None if value is None else str(value)


def _persona_ok(row: Any, f: MetricsFilter) -> bool:
    return f.persona is None or persona_of(row) == f.persona


def _model_ok(provider: str | None, slug: str | None, f: MetricsFilter) -> bool:
    return f.model is None or f.model.matches(provider, slug)


def _message_filters(f: MetricsFilter) -> list[Any]:
    out: list[Any] = []
    if f.symbol is not None:
        out.append(ChatMessage.chart_symbol == f.symbol)
    if f.timeframe is not None:
        out.append(ChatMessage.chart_timeframe == f.timeframe)
    if f.model is not None:
        out.append(ChatMessage.model_slug == f.model.slug)
        if f.model.provider is not None:
            out.append(ChatMessage.model_provider == f.model.provider)
    return out


# The agent names stored in chat_messages.agent (app/agents/router.Route).
ANALYST_AGENT: Final = "analyst"
RESEARCH_AGENT: Final = "research"


# Answers that did not complete but may have proposed drawings first.
UNFINISHED_STATUSES: Final = ("error", "stopped")


def _answers_stmt(f: MetricsFilter, agent_clause: Any, *, with_unfinished: bool = False) -> Any:
    start, end = utc_bounds(f.first, f.last)
    status = ChatMessage.status == "complete"
    if with_unfinished:
        status = or_(
            status,
            and_(ChatMessage.status.in_(UNFINISHED_STATUSES), TurnMetric.proposed > 0),
        )
    return (
        select(ChatMessage, TurnMetric)
        .outerjoin(TurnMetric, TurnMetric.message_id == ChatMessage.id)
        .where(
            ChatMessage.role == "assistant",
            status,
            ChatMessage.created_at >= start,
            ChatMessage.created_at < end,
            agent_clause,
            *_message_filters(f),
        )
        .order_by(ChatMessage.created_at, ChatMessage.id)
        .limit(MAX_ROWS)
    )


def load_analyses(
    db: Session, f: MetricsFilter, *, with_unfinished: bool = False
) -> list[AnalysisRecord]:
    """Complete Analyst answers created within the filter's IST dates.

    ``with_unfinished`` adds answers that ended in an error or were stopped
    after proposing drawings (``complete`` False), for the review counts.
    """
    reflection_messages = select(ReflectionRun.message_id).where(
        ReflectionRun.message_id.is_not(None)
    )
    analyst_only = and_(
        # NULL: a row written before migration 0011 recorded the agent.
        or_(ChatMessage.agent.is_(None), ChatMessage.agent == ANALYST_AGENT),
        ChatMessage.id.not_in(reflection_messages),
    )
    return _records(db, _answers_stmt(f, analyst_only, with_unfinished=with_unfinished), f)


def load_research_answers(db: Session, f: MetricsFilter) -> list[AnalysisRecord]:
    """Complete Research agent answers within the filter, reported apart from analyses."""
    return _records(db, _answers_stmt(f, ChatMessage.agent == RESEARCH_AGENT), f)


def _records(db: Session, stmt: Any, f: MetricsFilter) -> list[AnalysisRecord]:
    out: list[AnalysisRecord] = []
    for message, metric in db.execute(stmt):
        if not _persona_ok(message, f):
            continue
        applied = message.applied if isinstance(message.applied, Mapping) else {}
        if not f.knowledge_ok(applied):
            continue
        out.append(
            AnalysisRecord(
                id=message.id,
                session_id=message.session_id,
                created_at=message.created_at,
                provider=message.model_provider,
                slug=message.model_slug,
                symbol=message.chart_symbol,
                timeframe=message.chart_timeframe,
                persona_id=persona_of(message),
                latency_ms=_int(message.latency_ms),
                total_tokens=total_tokens(message.usage),
                applied=applied,
                proposed=metric.proposed if metric else 0,
                accepted=metric.accepted if metric else 0,
                rejected=metric.rejected if metric else 0,
                edited=metric.edited if metric else 0,
                edits=edit_sizes(metric.edit_distance) if metric else (),
                annotation_ids=created_annotation_ids(message.annotations),
                complete=message.status == "complete",
            )
        )
    return out


def normalise_reason(reason: str | None) -> str | None:
    """One line, single spaces, cut to ``MAX_REASON_CHARS``; None when blank."""
    if reason is None:
        return None
    text = " ".join(str(reason).split())
    if not text:
        return None
    if len(text) > MAX_REASON_CHARS:
        text = text[: MAX_REASON_CHARS - 3].rstrip() + "..."
    return text


def _chunks(values: list[str], size: int = 500) -> Iterable[list[str]]:
    # SQLite caps bound parameters per statement; stay well under it.
    for i in range(0, len(values), size):
        yield values[i : i + size]


def load_rejections(db: Session, analyses: list[AnalysisRecord]) -> list[RejectionRecord]:
    """Agent drawings of ``analyses`` that stand rejected now, with their last reject reason."""
    owner = {aid: a.id for a in analyses for aid in a.annotation_ids}
    if not owner:
        return []
    rejected: list[str] = []
    for chunk in _chunks(sorted(owner)):
        rejected.extend(
            db.scalars(
                select(Annotation.id).where(
                    Annotation.id.in_(chunk),
                    Annotation.author == "agent",
                    Annotation.status == "rejected",
                    Annotation.deleted_at.is_(None),
                )
            )
        )
    last: dict[str, AnnotationEvent] = {}
    for chunk in _chunks(sorted(rejected)):
        events = db.scalars(
            select(AnnotationEvent)
            .where(
                AnnotationEvent.annotation_id.in_(chunk),
                AnnotationEvent.kind == "rejected",
                AnnotationEvent.actor == "human",
            )
            .order_by(AnnotationEvent.id)
        )
        for event in events:
            last[event.annotation_id] = event
    return [
        RejectionRecord(
            annotation_id=annotation_id,
            message_id=owner[annotation_id],
            reason=normalise_reason(event.reason),
            rejected_at=event.created_at,
        )
        for annotation_id, event in sorted(last.items())
    ]


def load_lessons(db: Session, f: MetricsFilter) -> list[LessonRecord]:
    """Lessons created within the filter's dates.

    Symbol and timeframe filter on the lesson's own fields. Model and persona
    filter on the agent answer the lesson corrects, so a lesson with no
    agent answer (pure Teach mode) only counts when neither is set.
    """
    start, end = utc_bounds(f.first, f.last)
    stmt = (
        select(Lesson, ChatMessage)
        .outerjoin(ChatMessage, ChatMessage.id == Lesson.agent_message_id)
        .where(Lesson.created_at >= start, Lesson.created_at < end)
        .order_by(Lesson.created_at, Lesson.id)
        .limit(MAX_ROWS)
    )
    if f.symbol is not None:
        stmt = stmt.where(Lesson.symbol == f.symbol)
    if f.timeframe is not None:
        stmt = stmt.where(Lesson.timeframe == f.timeframe)
    out: list[LessonRecord] = []
    for lesson, message in db.execute(stmt):
        if f.model is not None or f.persona is not None:
            if message is None:
                continue
            if not _model_ok(message.model_provider, message.model_slug, f):
                continue
            if not _persona_ok(message, f):
                continue
        out.append(
            LessonRecord(id=lesson.id, session_id=lesson.session_id, created_at=lesson.created_at)
        )
    return out


def _scope_names(scope: Any, key: str, value: str) -> bool:
    """True when the scope list ``key`` is empty (global) or contains ``value``.

    Symbols compare case-insensitively. Timeframe codes are case-sensitive
    ("3m" is 3 minutes, "3M" 3 months), so they compare exactly after the
    one normalisation every timeframe gets ("1H" is "1h"), as the analyses
    and lessons filters do in SQL.
    """
    items = scope.get(key) if isinstance(scope, Mapping) else None
    if not items:
        return True
    names = [str(i) for i in items if isinstance(i, str)]
    if key == "timeframes":
        return normalise_tf_code(value) in {normalise_tf_code(i) for i in names}
    return value.upper() in {i.upper() for i in names}


def load_proposals(db: Session, f: MetricsFilter) -> list[ProposalRecord]:
    """Proposals decided within the dates, plus pending ones created within them.

    Symbol and timeframe match the proposal's scope (a global scope matches
    every symbol). Proposals carry no persona, so the persona filter does
    not apply to them; the model filter matches the Reflection model.
    """
    start, end = utc_bounds(f.first, f.last)
    decided = and_(
        Proposal.status != "pending", Proposal.decided_at >= start, Proposal.decided_at < end
    )
    pending = and_(
        Proposal.status == "pending", Proposal.created_at >= start, Proposal.created_at < end
    )
    stmt = (
        select(Proposal)
        .where(or_(decided, pending))
        .order_by(Proposal.created_at, Proposal.id)
        .limit(MAX_ROWS)
    )
    out: list[ProposalRecord] = []
    for row in db.scalars(stmt):
        if not _model_ok(row.model_provider, row.model_slug, f):
            continue
        if f.symbol is not None and not _scope_names(row.scope, "symbols", f.symbol):
            continue
        if f.timeframe is not None and not _scope_names(row.scope, "timeframes", f.timeframe):
            continue
        out.append(
            ProposalRecord(
                id=row.id,
                kind=row.kind,
                status=row.status,
                created_at=row.created_at,
                decided_at=row.decided_at,
                provider=row.model_provider,
                slug=row.model_slug,
                edit_distance=row.edit_distance,
            )
        )
    return out


def _persona_scope_ok(skill: Skill, f: MetricsFilter) -> bool:
    # A skill with no persona scope is shared by every persona.
    return f.persona is None or skill.persona_scope in (None, f.persona)


def load_replays(db: Session, f: MetricsFilter) -> list[ReplayRecord]:
    """Finished replay runs within the dates, with their skill version.

    The model filter matches the model that wrote the version (the
    Skill-builder's); symbol and timeframe match the version's triggers (no
    symbols listed means the skill applies to every symbol).
    """
    start, end = utc_bounds(f.first, f.last)
    stmt = (
        select(SkillTestRun, SkillVersion, Skill)
        .join(SkillVersion, SkillVersion.id == SkillTestRun.skill_version_id)
        .join(Skill, Skill.id == SkillVersion.skill_id)
        .where(
            SkillTestRun.status == "finished",
            SkillTestRun.finished_at.is_not(None),
            SkillTestRun.finished_at >= start,
            SkillTestRun.finished_at < end,
        )
        .order_by(SkillTestRun.finished_at, SkillTestRun.id)
        .limit(MAX_ROWS)
    )
    out: list[ReplayRecord] = []
    for run, version, skill in db.execute(stmt):
        if not _model_ok(version.model_provider, version.model_slug, f):
            continue
        if not _persona_scope_ok(skill, f):
            continue
        if f.symbol is not None and not _scope_names(version.triggers, "symbols", f.symbol):
            continue
        if f.timeframe is not None and not _scope_names(
            version.triggers, "timeframes", f.timeframe
        ):
            continue
        out.append(
            ReplayRecord(
                run_id=run.id,
                skill_id=skill.id,
                skill_name=skill.name,
                skill_title=version.title or skill.title,
                version=version.version,
                version_status=version.status,
                provider=version.model_provider,
                slug=version.model_slug,
                pass_rate=run.pass_rate,
                lessons_matched=run.lessons_matched,
                lessons_passed=run.lessons_passed,
                finished_at=run.finished_at,  # type: ignore[arg-type]
            )
        )
    return out
