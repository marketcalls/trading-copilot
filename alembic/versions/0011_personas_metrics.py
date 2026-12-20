"""Personas and the Phase 9 metrics columns.

* ``personas`` (app/db/models/persona.py documents every column), seeded
  with the default persona, which matches the Analyst's behaviour before
  Phase 9 (neutral tone, balanced verbosity and risk stance, no focus, no
  extra rules, the structured brief);
* ``chat_sessions.persona_id``: the persona a chat uses;
* ``chat_messages.persona_id`` and ``chat_messages.agent``: the persona that
  shaped an answer and the agent that wrote it;
* ``turn_metrics.persona_id``: the same persona, for the dashboard filters;
* ``best_practices.persona_scope`` and ``memory_links.persona_scope``: null
  (shared by every persona) or the id of the one persona they apply to;
  skills already have ``persona_scope`` (migration 0010);
* indexes the Learning dashboard and the per-model metrics read by.

Every new column is added with a plain ``ALTER TABLE ADD COLUMN`` (no table
rebuild) and without a foreign key: with foreign keys enforced, rebuilding
``chat_sessions`` or ``chat_messages`` in batch mode would cascade-delete
their messages, tool results and blocks. The persona service clears the
references itself when a persona is deleted.

Revision ID: 0011_personas_metrics
Revises: 0010_skills
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa

from alembic import op

revision: str = "0011_personas_metrics"
down_revision: str | None = "0010_skills"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen copies of the constants in app/db/models/persona.py.
_TONES = "tone IN ('neutral', 'direct', 'friendly', 'teaching')"
_VERBOSITY = "verbosity IN ('concise', 'balanced', 'detailed')"
_RISK = "risk_stance IN ('conservative', 'balanced', 'opportunistic')"
_FORMATS = "output_format IN ('structured_brief', 'checklist_brief', 'scenario_brief')"
DEFAULT_PERSONA_ID = "persona-default"

# (table, index name, columns) of the indexes this revision adds.
_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    ("chat_messages", "ix_chat_messages_created", ["created_at"]),
    ("chat_messages", "ix_chat_messages_model", ["model_provider", "model_slug"]),
    ("chat_messages", "ix_chat_messages_persona", ["persona_id"]),
    ("turn_metrics", "ix_turn_metrics_created", ["created_at"]),
    ("proposals", "ix_proposals_decided", ["decided_at"]),
    ("annotation_events", "ix_annotation_events_created", ["created_at"]),
    ("lessons", "ix_lessons_created", ["created_at"]),
)

# (table, column) of the plain reference columns this revision adds.
_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("chat_sessions", "persona_id", 36),
    ("chat_messages", "persona_id", 36),
    ("chat_messages", "agent", 16),
    ("turn_metrics", "persona_id", 36),
    ("best_practices", "persona_scope", 36),
    ("memory_links", "persona_scope", 36),
)


def upgrade() -> None:
    personas = op.create_table(
        "personas",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("name", sa.String(length=60), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("tone", sa.String(length=16), nullable=False),
        sa.Column("verbosity", sa.String(length=16), nullable=False),
        sa.Column("risk_stance", sa.String(length=16), nullable=False),
        sa.Column("focus", sa.JSON(), nullable=False),
        sa.Column("always_rules", sa.JSON(), nullable=False),
        sa.Column("never_rules", sa.JSON(), nullable=False),
        sa.Column("output_format", sa.String(length=32), nullable=False),
        sa.Column("is_default", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(_TONES, name=op.f("ck_personas_tone")),
        sa.CheckConstraint(_VERBOSITY, name=op.f("ck_personas_verbosity")),
        sa.CheckConstraint(_RISK, name=op.f("ck_personas_risk_stance")),
        sa.CheckConstraint(_FORMATS, name=op.f("ck_personas_output_format")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_personas")),
        sa.UniqueConstraint("name", name="uq_personas_name"),
    )
    # Naive UTC, as UTCDateTime stores it.
    now = datetime.now(UTC).replace(tzinfo=None)
    op.bulk_insert(
        personas,
        [
            {
                "id": DEFAULT_PERSONA_ID,
                "name": "Analyst (default)",
                "role": "Chart analysis partner",
                "tone": "neutral",
                "verbosity": "balanced",
                "risk_stance": "balanced",
                "focus": {"markets": [], "styles": []},
                "always_rules": [],
                "never_rules": [],
                "output_format": "structured_brief",
                "is_default": True,
                "created_at": now,
                "updated_at": now,
            }
        ],
    )
    for table, column, length in _COLUMNS:
        op.add_column(table, sa.Column(column, sa.String(length=length), nullable=True))
    # Chats that exist before this revision were answered by the behaviour the
    # default persona keeps, so they point at it. Answers and metrics rows keep
    # NULL: which persona wrote them was not recorded, and the dashboard says so.
    op.execute(
        sa.text("UPDATE chat_sessions SET persona_id = :pid WHERE persona_id IS NULL").bindparams(
            pid=DEFAULT_PERSONA_ID
        )
    )
    for table, name, columns in _INDEXES:
        op.create_index(name, table, columns)


def downgrade() -> None:
    for table, name, _columns in reversed(_INDEXES):
        op.drop_index(name, table_name=table)
    # A plain ALTER TABLE DROP COLUMN (SQLite 3.35+), never a batch rebuild,
    # for the same cascade reason as above. Their indexes are gone by now.
    for table, column, _length in reversed(_COLUMNS):
        op.drop_column(table, column)
    op.drop_table("personas")
