"""Personas (Phase 9): how the Analyst and the Research agent sound and what they focus on.

A persona is a saved set of style preferences: a name, a role line, a tone,
a verbosity, a risk stance, the markets and trading styles to focus on,
"always" and "never" rules and an output format. Several can be saved;
exactly one is the default (new chats start with it) and every chat session
names the one it uses (``chat_sessions.persona_id``).

A persona only shapes style and emphasis. It is rendered into the agents'
instructions inside a fenced, size-limited data section, and the safety
rules (no orders, facts apart from interpretation, never invent prices,
secrets never sent) are repeated after it, so persona text can never
override them (app/services/personas/render.py).

``focus`` is ``{"markets": [...], "styles": [...]}``; ``always_rules`` and
``never_rules`` are lists of short single-line strings. The CHECK lists are
copied into migration 0011 as frozen snapshots.

References to a persona from other tables (chat sessions, messages, turn
metrics, best practice, memory and skill scopes) are plain string columns
without a database foreign key: adding a foreign key to an existing SQLite
table means rebuilding it, and with foreign keys enforced a rebuild of
``chat_sessions`` would cascade into every message. The persona service
clears those references itself when a persona is deleted.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, CheckConstraint, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, utcnow

# Frozen again in migration 0011.
PERSONA_TONES: tuple[str, ...] = ("neutral", "direct", "friendly", "teaching")
PERSONA_VERBOSITY: tuple[str, ...] = ("concise", "balanced", "detailed")
PERSONA_RISK_STANCES: tuple[str, ...] = ("conservative", "balanced", "opportunistic")
PERSONA_OUTPUT_FORMATS: tuple[str, ...] = ("structured_brief", "checklist_brief", "scenario_brief")

# The seeded default persona: a fixed id so seeding is idempotent.
DEFAULT_PERSONA_ID = "persona-default"


def _in_list(column: str, values: tuple[str, ...]) -> str:
    """SQL ``column IN ('a', 'b')`` from a constant list (values are fixed literals)."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Persona(Base):
    """One saved persona."""

    __tablename__ = "personas"
    __table_args__ = (
        UniqueConstraint("name", name="uq_personas_name"),
        CheckConstraint(_in_list("tone", PERSONA_TONES), name="tone"),
        CheckConstraint(_in_list("verbosity", PERSONA_VERBOSITY), name="verbosity"),
        CheckConstraint(_in_list("risk_stance", PERSONA_RISK_STANCES), name="risk_stance"),
        CheckConstraint(_in_list("output_format", PERSONA_OUTPUT_FORMATS), name="output_format"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(60))
    role: Mapped[str] = mapped_column(Text, default="")
    tone: Mapped[str] = mapped_column(String(16), default="neutral")
    verbosity: Mapped[str] = mapped_column(String(16), default="balanced")
    risk_stance: Mapped[str] = mapped_column(String(16), default="balanced")
    # {"markets": [...], "styles": [...]}
    focus: Mapped[Any] = mapped_column(JSON)
    always_rules: Mapped[Any] = mapped_column(JSON)
    never_rules: Mapped[Any] = mapped_column(JSON)
    output_format: Mapped[str] = mapped_column(String(32), default="structured_brief")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"Persona(id={self.id!r}, name={self.name!r}, default={self.is_default})"
