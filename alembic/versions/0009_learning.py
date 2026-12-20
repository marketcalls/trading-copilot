"""The learning loop's knowledge layer (Phase 7).

``reflection_runs``, ``proposals``, ``best_practices``,
``best_practice_versions``, ``memory_links`` and ``turn_metrics``. The
model module documents every column (app/db/models/learning.py). Approved
memories themselves live in Agno's table in data/agno.db, which Alembic
does not own.

The CHECK lists are frozen copies of the constants in
app/db/models/learning.py (migrations must stay snapshots even if those
lists grow later).

Revision ID: 0009_learning
Revises: 0008_attachments_lessons
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0009_learning"
down_revision: str | None = "0008_attachments_lessons"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "reflection_runs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("trigger", sa.String(length=16), nullable=False),
        sa.Column("lesson_ids", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="running", nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("model_provider", sa.String(length=16), nullable=True),
        sa.Column("model_slug", sa.String(length=128), nullable=True),
        sa.Column("usage", sa.JSON(), nullable=True),
        sa.Column("error", sa.JSON(), nullable=True),
        sa.Column("message_id", sa.String(length=36), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            "trigger IN ('button', 'chat')", name=op.f("ck_reflection_runs_trigger")
        ),
        sa.CheckConstraint(
            "status IN ('running', 'complete', 'stopped', 'error')",
            name=op.f("ck_reflection_runs_status"),
        ),
        sa.ForeignKeyConstraint(
            ["message_id"],
            ["chat_messages.id"],
            name=op.f("fk_reflection_runs_message_id_chat_messages"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reflection_runs")),
    )
    op.create_index("ix_reflection_runs_started", "reflection_runs", ["started_at"])

    op.create_table(
        "proposals",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("scope", sa.JSON(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=True),
        sa.Column("confidence", sa.String(length=8), nullable=True),
        sa.Column("model_provider", sa.String(length=16), nullable=True),
        sa.Column("model_slug", sa.String(length=128), nullable=True),
        sa.Column("reflection_run_id", sa.String(length=36), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("result_ref", sa.JSON(), nullable=True),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("edited_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("original_content", sa.JSON(), nullable=True),
        sa.Column("edit_distance", sa.Float(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('memory', 'best_practice', 'preference', 'skill_draft')",
            name=op.f("ck_proposals_kind"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'edited')",
            name=op.f("ck_proposals_status"),
        ),
        sa.CheckConstraint(
            "confidence IS NULL OR confidence IN ('low', 'medium', 'high')",
            name=op.f("ck_proposals_confidence"),
        ),
        sa.ForeignKeyConstraint(
            ["reflection_run_id"],
            ["reflection_runs.id"],
            name=op.f("fk_proposals_reflection_run_id_reflection_runs"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_proposals")),
    )
    op.create_index("ix_proposals_fingerprint", "proposals", ["fingerprint"])
    op.create_index("ix_proposals_edited_fingerprint", "proposals", ["edited_fingerprint"])
    op.create_index("ix_proposals_status_created", "proposals", ["status", "created_at"])

    op.create_table(
        "best_practices",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("current_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("scope", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_best_practices")),
    )

    op.create_table(
        "best_practice_versions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("best_practice_id", sa.String(length=36), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=True),
        sa.Column("scope", sa.JSON(), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("rules", sa.JSON(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=True),
        sa.Column("example_attachment_ids", sa.JSON(), nullable=True),
        sa.Column("created_from_proposal_id", sa.String(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("version > 0", name=op.f("ck_best_practice_versions_version_positive")),
        sa.ForeignKeyConstraint(
            ["best_practice_id"],
            ["best_practices.id"],
            name=op.f("fk_best_practice_versions_best_practice_id_best_practices"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_from_proposal_id"],
            ["proposals.id"],
            name=op.f("fk_best_practice_versions_created_from_proposal_id_proposals"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_best_practice_versions")),
        sa.UniqueConstraint(
            "best_practice_id", "version", name="uq_best_practice_versions_practice_version"
        ),
    )

    op.create_table(
        "memory_links",
        sa.Column("memory_id", sa.String(length=64), nullable=False),
        sa.Column("proposal_id", sa.String(length=36), nullable=True),
        sa.Column("scope", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["proposal_id"],
            ["proposals.id"],
            name=op.f("fk_memory_links_proposal_id_proposals"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("memory_id", name=op.f("pk_memory_links")),
    )

    op.create_table(
        "turn_metrics",
        sa.Column("message_id", sa.String(length=36), nullable=False),
        sa.Column("proposed", sa.Integer(), server_default="0", nullable=False),
        sa.Column("accepted", sa.Integer(), server_default="0", nullable=False),
        sa.Column("rejected", sa.Integer(), server_default="0", nullable=False),
        sa.Column("edited", sa.Integer(), server_default="0", nullable=False),
        sa.Column("edit_distance", sa.JSON(), nullable=True),
        sa.Column("lessons_created", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["message_id"],
            ["chat_messages.id"],
            name=op.f("fk_turn_metrics_message_id_chat_messages"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("message_id", name=op.f("pk_turn_metrics")),
    )


def downgrade() -> None:
    op.drop_table("turn_metrics")
    op.drop_table("memory_links")
    op.drop_table("best_practice_versions")
    op.drop_table("best_practices")
    op.drop_index("ix_proposals_status_created", table_name="proposals")
    op.drop_index("ix_proposals_edited_fingerprint", table_name="proposals")
    op.drop_index("ix_proposals_fingerprint", table_name="proposals")
    op.drop_table("proposals")
    op.drop_index("ix_reflection_runs_started", table_name="reflection_runs")
    op.drop_table("reflection_runs")
