"""Skills (Phase 8): versioned, approved procedures the Analyst can follow.

A skill is a named procedure (trigger conditions, step-by-step instructions
and the analysis tool parameters to use) that the Skill-builder agent drafts
from approved knowledge, or the user imports, and that only becomes active
after the user approves a tested version. Nothing here changes the
Analyst's behaviour until a version is approved and the skill is enabled.

``skills``
    One row per skill. ``name`` is the Agno SKILL.md name (lower-case
    letters, digits and single hyphens, at most 64, unique) and never
    changes, because it is also the export directory name. ``title`` is the
    human label of the current version. ``current_version`` names the
    approved version the Analyst uses (null until the first approval);
    ``enabled`` is the user's on/off switch. ``persona_scope`` is null for a
    skill shared by every persona (Phase 9 adds personas).

``skill_versions``
    v1, v2 ... of a skill. ``status`` is draft (just written), testing (a
    replay is running or ran), approved (the user approved it; the current
    one is the live one), rejected (with ``decision_reason``) or superseded
    (an earlier approved version replaced by a later approval or a
    rollback). The procedure itself is ``description``, ``triggers``
    (symbols, exchanges, timeframes, task_tags, phrases), ``steps`` (a list
    of instruction texts), ``tool_params`` (analysis_prefs field names and
    values, see app/services/skills/model.py) and ``allowed_tools``;
    ``body_markdown`` is the rendered SKILL.md body. ``source`` says who
    wrote it (agent, import, user_edit), with the proposal or builder run
    and the model that produced it.

``skill_examples``
    The examples of a version: a lesson, a lesson image (attachment) or a
    lesson's chart snapshot, with a caption. Example images reach the model
    only with a vision model, at most two per turn.

``skill_test_runs``
    One replay of a version against past lessons (app/services/skills/
    replay.py): counts, the pass rate, the previous version's pass rate for
    comparison, the tolerance used and per-lesson ``results``. Approval
    needs at least one finished run.

``skill_builder_runs``
    One run of the Skill-builder agent, started by the user: trigger,
    status, summary, the model and its usage.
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

# Frozen again in migration 0010.
SKILL_VERSION_STATUSES: tuple[str, ...] = (
    "draft",
    "testing",
    "approved",
    "rejected",
    "superseded",
)
SKILL_SOURCES: tuple[str, ...] = ("agent", "import", "user_edit")
SKILL_EXAMPLE_KINDS: tuple[str, ...] = ("lesson", "attachment", "chart_snapshot")
SKILL_TEST_STATUSES: tuple[str, ...] = ("running", "finished", "error")
SKILL_BUILDER_TRIGGERS: tuple[str, ...] = ("button", "chat")
SKILL_BUILDER_STATUSES: tuple[str, ...] = ("running", "complete", "stopped", "error")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    """SQL ``column IN ('a', 'b')`` from a constant list (values are fixed literals)."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class SkillBuilderRun(Base):
    """One user-started run of the Skill-builder agent."""

    __tablename__ = "skill_builder_runs"
    __table_args__ = (
        CheckConstraint(_in_list("trigger", SKILL_BUILDER_TRIGGERS), name="trigger"),
        CheckConstraint(_in_list("status", SKILL_BUILDER_STATUSES), name="status"),
        Index("ix_skill_builder_runs_started", "started_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    trigger: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="running", server_default="running")
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    model_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    model_slug: Mapped[str | None] = mapped_column(String(128), nullable=True)
    usage: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    # {code, text} when the run failed (never a credential).
    error: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    def __repr__(self) -> str:
        return f"SkillBuilderRun(id={self.id!r}, status={self.status!r})"


class Skill(Base):
    """A named skill; ``current_version`` names the approved, live version."""

    __tablename__ = "skills"
    __table_args__ = (UniqueConstraint("name", name="uq_skills_name"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(200))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    current_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Null: shared by every persona (Phase 9 adds personas).
    persona_scope: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"Skill(id={self.id!r}, name={self.name!r}, v={self.current_version})"


class SkillVersion(Base):
    """One version of a skill: its procedure, parameters, status and provenance."""

    __tablename__ = "skill_versions"
    __table_args__ = (
        UniqueConstraint("skill_id", "version", name="uq_skill_versions_skill_version"),
        CheckConstraint("version > 0", name="version_positive"),
        CheckConstraint(_in_list("status", SKILL_VERSION_STATUSES), name="status"),
        CheckConstraint(_in_list("source", SKILL_SOURCES), name="source"),
        Index("ix_skill_versions_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    skill_id: Mapped[str] = mapped_column(String(36), ForeignKey("skills.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="draft", server_default="draft")
    # The title as it was in this version (the skill row keeps the current one).
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text)
    # {symbols, exchanges, timeframes, task_tags, phrases}
    triggers: Mapped[Any] = mapped_column(JSON)
    # [instruction text, ...]
    steps: Mapped[Any] = mapped_column(JSON)
    # {analysis_prefs field: value}
    tool_params: Mapped[Any] = mapped_column(JSON)
    # [Analyst tool name, ...] the steps use (Agno allowed-tools).
    allowed_tools: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    body_markdown: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(16))
    source_proposal_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("proposals.id", ondelete="SET NULL"), nullable=True
    )
    builder_run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("skill_builder_runs.id", ondelete="SET NULL"), nullable=True
    )
    model_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    model_slug: Mapped[str | None] = mapped_column(String(128), nullable=True)
    change_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        return f"SkillVersion(skill_id={self.skill_id!r}, v={self.version}, {self.status!r})"


class SkillExample(Base):
    """An example of a skill version: a lesson, a lesson image or a chart snapshot."""

    __tablename__ = "skill_examples"
    __table_args__ = (
        CheckConstraint(_in_list("kind", SKILL_EXAMPLE_KINDS), name="kind"),
        Index("ix_skill_examples_version", "skill_version_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    skill_version_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("skill_versions.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(String(16))
    # A lesson id (lesson, chart_snapshot) or an attachment id (attachment).
    ref_id: Mapped[str] = mapped_column(String(36))
    caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"SkillExample(version={self.skill_version_id}, {self.kind}={self.ref_id!r})"


class SkillTestRun(Base):
    """One replay of a skill version against past lessons."""

    __tablename__ = "skill_test_runs"
    __table_args__ = (
        CheckConstraint(_in_list("status", SKILL_TEST_STATUSES), name="status"),
        Index("ix_skill_test_runs_version", "skill_version_id", "started_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    skill_version_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("skill_versions.id", ondelete="CASCADE")
    )
    status: Mapped[str] = mapped_column(String(16), default="running", server_default="running")
    lessons_total: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    lessons_matched: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    lessons_passed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    lessons_skipped: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 0..1, null when no lesson matched.
    pass_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    previous_pass_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    # {atr: 0.5, bars: 2}
    tolerance: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    # [{lesson_id, status, score, details}, ...]
    results: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    def __repr__(self) -> str:
        return f"SkillTestRun(id={self.id!r}, status={self.status!r}, rate={self.pass_rate})"
