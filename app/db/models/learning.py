"""The learning loop's knowledge layer: proposals, best practices, memories, runs, metrics.

Nothing here changes the Analyst's behaviour on its own. The Reflection
agent writes ``proposals``; only a click by the user turns one into
knowledge (docs/phase0-research.md: approve everything):

``proposals``
    One suggestion of the Reflection agent: ``kind`` (memory, best_practice,
    preference, skill_draft), ``title``, the proposed ``content`` (shape per
    kind, see app/services/learning/proposals.py), its ``scope`` (symbols,
    exchanges, timeframes, task tags; all empty means global), its
    ``evidence`` (lesson ids with short quotes, the count and whether any
    lesson is marked important), ``rationale``, ``confidence`` and the model
    that produced it. ``status`` is pending until the user decides:
    approved, edited (edited then approved) or rejected (with
    ``decision_reason``). ``fingerprint`` identifies the proposed thing
    (kind, normalised content, scope; a preference has no scope, it is
    global) for dedupe and for remembering rejections, and
    ``edited_fingerprint`` the text the user approved after an edit.
    ``result_ref`` points at what an approval created (a memory id, a
    best practice and version, the preference values before and after).
    ``original_content`` and ``edit_distance`` keep how much the user
    changed an edited proposal, for the Phase 9 dashboard.

``best_practices`` and ``best_practice_versions``
    A scoped rule set the Analyst applies when it is enabled. Every edit
    adds a version (v1, v2 ...) and ``current_version`` names the live one;
    each version keeps its title, scope, evidence lessons and example images.

``memory_links``
    Approved memories live in Agno's own table (data/agno.db, written
    through MemoryManager). This row keeps what Agno has no column for: the
    proposal it came from and its scope.

``reflection_runs``
    One run of the Reflection agent, started by the user (a button on the
    Learning page or a chat request): the lessons it read, the model, usage,
    status and its short summary.

``turn_metrics``
    Per assistant message: annotations proposed, and how many the user
    accepted, rejected or edited (refreshed from annotation events), the
    edit distance of the edits and the lessons the turn created.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, utcnow

# Frozen again in migration 0009.
PROPOSAL_KINDS: tuple[str, ...] = ("memory", "best_practice", "preference", "skill_draft")
PROPOSAL_STATUSES: tuple[str, ...] = ("pending", "approved", "rejected", "edited")
PROPOSAL_CONFIDENCE: tuple[str, ...] = ("low", "medium", "high")
REFLECTION_TRIGGERS: tuple[str, ...] = ("button", "chat")
REFLECTION_STATUSES: tuple[str, ...] = ("running", "complete", "stopped", "error")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    """SQL ``column IN ('a', 'b')`` from a constant list (values are fixed literals)."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class ReflectionRun(Base):
    """One user-started run of the Reflection agent."""

    __tablename__ = "reflection_runs"
    __table_args__ = (
        CheckConstraint(_in_list("trigger", REFLECTION_TRIGGERS), name="trigger"),
        CheckConstraint(_in_list("status", REFLECTION_STATUSES), name="status"),
        Index("ix_reflection_runs_started", "started_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    trigger: Mapped[str] = mapped_column(String(16))
    # [lesson id, ...] the run was given or read.
    lesson_ids: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="running", server_default="running")
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    model_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    model_slug: Mapped[str | None] = mapped_column(String(128), nullable=True)
    usage: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    # {code, text} when the run failed (never a credential).
    error: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    # The assistant chat message of a chat-triggered run.
    message_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True
    )
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    def __repr__(self) -> str:
        return f"ReflectionRun(id={self.id!r}, status={self.status!r})"


class Proposal(Base):
    """One proposed memory, best practice, preference change or skill draft."""

    __tablename__ = "proposals"
    __table_args__ = (
        CheckConstraint(_in_list("kind", PROPOSAL_KINDS), name="kind"),
        CheckConstraint(_in_list("status", PROPOSAL_STATUSES), name="status"),
        CheckConstraint(
            f"confidence IS NULL OR {_in_list('confidence', PROPOSAL_CONFIDENCE)}",
            name="confidence",
        ),
        Index("ix_proposals_fingerprint", "fingerprint"),
        Index("ix_proposals_edited_fingerprint", "edited_fingerprint"),
        Index("ix_proposals_status_created", "status", "created_at"),
        Index("ix_proposals_decided", "decided_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(200))
    content: Mapped[Any] = mapped_column(JSON)
    # {symbols: [], exchanges: [], timeframes: [], task_tags: []}; all empty is global.
    scope: Mapped[Any] = mapped_column(JSON)
    # {lessons: [{lesson_id, quote, important}], count, important, previously_rejected?}
    evidence: Mapped[Any] = mapped_column(JSON)
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[str | None] = mapped_column(String(8), nullable=True)
    model_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    model_slug: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reflection_run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("reflection_runs.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_ref: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    # The fingerprint of what the user approved after editing, so the text
    # actually in effect dedupes too (the original stays in ``fingerprint``).
    edited_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # What the Reflection agent proposed, kept when the user edited it.
    original_content: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    # 0 (unchanged) to 1 (rewritten), for an edited proposal.
    edit_distance: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"Proposal(id={self.id!r}, kind={self.kind!r}, status={self.status!r})"


class BestPractice(Base):
    """A scoped rule set; ``current_version`` names the live version."""

    __tablename__ = "best_practices"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    current_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    scope: Mapped[Any] = mapped_column(JSON)
    # Phase 9: null is shared by every persona; a persona id limits it to that persona.
    persona_scope: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"BestPractice(id={self.id!r}, title={self.title!r}, v={self.current_version})"


class BestPracticeVersion(Base):
    """One version of a best practice: its text, rules, evidence and example images."""

    __tablename__ = "best_practice_versions"
    __table_args__ = (
        UniqueConstraint(
            "best_practice_id", "version", name="uq_best_practice_versions_practice_version"
        ),
        CheckConstraint("version > 0", name="version_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    best_practice_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("best_practices.id", ondelete="CASCADE")
    )
    version: Mapped[int] = mapped_column(Integer)
    # Title and scope as they were when this version was live, so the audit
    # trail and an answer's "applied v1" record show where v1 applied.
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    scope: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    body: Mapped[str] = mapped_column(Text)
    rules: Mapped[Any] = mapped_column(JSON)
    evidence: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    example_attachment_ids: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    created_from_proposal_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("proposals.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"BestPracticeVersion(best_practice_id={self.best_practice_id!r}, v={self.version})"


class MemoryLink(Base):
    """The proposal and scope of an approved memory stored in Agno's table."""

    __tablename__ = "memory_links"

    # Agno's memory_id (a uuid4 string).
    memory_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    proposal_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("proposals.id", ondelete="SET NULL"), nullable=True
    )
    scope: Mapped[Any] = mapped_column(JSON)
    # Phase 9: null is shared by every persona; a persona id limits it to that persona.
    persona_scope: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"MemoryLink(memory_id={self.memory_id!r})"


class TurnMetric(Base):
    """Review counters of one assistant answer, for the Phase 9 dashboard."""

    __tablename__ = "turn_metrics"
    __table_args__ = (Index("ix_turn_metrics_created", "created_at"),)

    message_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("chat_messages.id", ondelete="CASCADE"), primary_key=True
    )
    proposed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    accepted: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    rejected: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    edited: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # {annotation_id: {edits, bars, pct, atr}} of the user's edits.
    edit_distance: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    lessons_created: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Phase 9: the persona of the answer, copied here so the dashboard filters without a join.
    persona_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"TurnMetric(message_id={self.message_id!r}, proposed={self.proposed})"
