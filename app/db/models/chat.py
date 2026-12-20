"""Chat with the Analyst agent: sessions, messages, tool results and render blocks.

Traceability is the point of this schema. Every assistant message records the
model that produced it (provider and slug, also in ``model_uses``), the tools
it called with their arguments and result ids, the annotations it proposed,
the chart state version it saw, token usage and latency. The structured
brief is stored in parts: ``facts`` (each fact with the tool result ids it
rests on) apart from ``interpretation`` and its ``confidence``, so a later
reviewer can tell what came from a tool and what the model concluded.

``chat_tool_results`` keeps every tool result under its per-message id
(``tr_1``, ``tr_2`` ...). Render blocks (tables, charts, dashboards) never
carry numbers the model typed: ``chat_blocks.payload`` is filled by the
server from those stored results.

Ids of sessions, messages and blocks are uuid4 strings: they appear in URLs
and an unguessable id costs nothing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, utcnow

# Frozen again in migration 0006.
MESSAGE_ROLES: tuple[str, ...] = ("user", "assistant")
MESSAGE_STATUSES: tuple[str, ...] = ("streaming", "complete", "stopped", "error")
CONFIDENCE_LEVELS: tuple[str, ...] = ("low", "medium", "high")
BLOCK_KINDS: tuple[str, ...] = ("table", "chart", "dashboard")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    """SQL ``column IN ('a', 'b')`` from a constant list (values are fixed literals)."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class ChatSession(Base):
    """One conversation. Its id is also the Agno session id in data/agno.db."""

    __tablename__ = "chat_sessions"
    __table_args__ = (Index("ix_chat_sessions_user_updated", "user_id", "updated_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(200))
    # The instrument the conversation was last about (the workspace's).
    symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exchange: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Teach mode (migration 0008): the user explains and the agent asks and
    # captures lessons instead of running a full analysis.
    teach_mode: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # The persona this chat uses (migration 0011; a plain reference, see
    # app/db/models/persona.py). Null means the default persona.
    persona_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"ChatSession(id={self.id!r}, title={self.title!r})"


class ChatMessage(Base):
    """A user message or an assistant answer with its full trace."""

    __tablename__ = "chat_messages"
    __table_args__ = (
        CheckConstraint(_in_list("role", MESSAGE_ROLES), name="role"),
        CheckConstraint(_in_list("status", MESSAGE_STATUSES), name="status"),
        CheckConstraint(
            f"confidence IS NULL OR {_in_list('confidence', CONFIDENCE_LEVELS)}",
            name="confidence",
        ),
        Index("ix_chat_messages_session_seq", "session_id", "seq"),
        # Phase 9 dashboard and per-model metrics filter by time, model and persona.
        Index("ix_chat_messages_created", "created_at"),
        Index("ix_chat_messages_model", "model_provider", "model_slug"),
        Index("ix_chat_messages_persona", "persona_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("chat_sessions.id", ondelete="CASCADE")
    )
    # Order within the session; timestamps can tie.
    seq: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="complete")
    content: Mapped[str] = mapped_column(Text, default="")
    # Structured brief, stored apart: [{text, result_ids[], verified}].
    facts: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    interpretation: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # Applied memories, best practices and skills (empty lists until Phase 6+).
    applied: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    # {created: [annotation ids], rejected: [{error, ...}]}
    annotations: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    # [{call_id, name, args, result_id, ok, summary}]
    tool_calls: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    warnings: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    error: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    model_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    model_slug: Mapped[str | None] = mapped_column(String(128), nullable=True)
    run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # What the agent saw: chart identity and the chart state version.
    chart_symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    chart_exchange: Mapped[str | None] = mapped_column(String(16), nullable=True)
    chart_timeframe: Mapped[str | None] = mapped_column(String(16), nullable=True)
    chart_state_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Whether a chart snapshot came with the user message and was sent on.
    image_attached: Mapped[bool] = mapped_column(Boolean, default=False)
    usage: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # What the per-turn context used: {visible_range: {from, to, source},
    # summaries: [{role, timeframe, from, to, error?}]} (migration 0007).
    context_trace: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    # Phase 9 (migration 0011): the persona that shaped this answer and the
    # agent that wrote it (analyst, research, reflection or skill_builder).
    persona_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    agent: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    def __repr__(self) -> str:
        return f"ChatMessage(id={self.id!r}, role={self.role!r}, status={self.status!r})"


class ChatToolResult(Base):
    """One tool call result of one assistant message, under its id ``tr_<n>``."""

    __tablename__ = "chat_tool_results"
    __table_args__ = (
        UniqueConstraint("message_id", "result_id", name="uq_chat_tool_results_message_result"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("chat_messages.id", ondelete="CASCADE")
    )
    result_id: Mapped[str] = mapped_column(String(16))
    tool: Mapped[str] = mapped_column(String(64))
    args: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    ok: Mapped[bool] = mapped_column(Boolean)
    summary: Mapped[str] = mapped_column(String(500), default="")
    data: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    # True when ``data`` was cut to the size cap (the note says how).
    truncated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"ChatToolResult(message_id={self.message_id!r}, result_id={self.result_id!r})"


class ChatBlock(Base):
    """A rendered table, chart or dashboard; ``payload`` holds server-filled values."""

    __tablename__ = "chat_blocks"
    __table_args__ = (
        CheckConstraint(_in_list("kind", BLOCK_KINDS), name="kind"),
        Index("ix_chat_blocks_message", "message_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    message_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("chat_messages.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(200), default="")
    # The model's spec, as sent (it references result ids, never values).
    spec: Mapped[Any] = mapped_column(JSON)
    payload: Mapped[Any] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"ChatBlock(id={self.id!r}, kind={self.kind!r})"
