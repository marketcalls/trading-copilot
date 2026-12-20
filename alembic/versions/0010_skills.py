"""Skills (Phase 8): versioned procedures, examples, replay test runs, builder runs.

``skill_builder_runs``, ``skills``, ``skill_versions``, ``skill_examples``
and ``skill_test_runs``. The model module documents every column
(app/db/models/skill.py).

The CHECK lists are frozen copies of the constants in
app/db/models/skill.py (migrations must stay snapshots even if those lists
grow later).

Revision ID: 0010_skills
Revises: 0009_learning
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0010_skills"
down_revision: str | None = "0009_learning"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "skill_builder_runs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("trigger", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="running", nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("model_provider", sa.String(length=16), nullable=True),
        sa.Column("model_slug", sa.String(length=128), nullable=True),
        sa.Column("usage", sa.JSON(), nullable=True),
        sa.Column("error", sa.JSON(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            "trigger IN ('button', 'chat')", name=op.f("ck_skill_builder_runs_trigger")
        ),
        sa.CheckConstraint(
            "status IN ('running', 'complete', 'stopped', 'error')",
            name=op.f("ck_skill_builder_runs_status"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_skill_builder_runs")),
    )
    op.create_index("ix_skill_builder_runs_started", "skill_builder_runs", ["started_at"])

    op.create_table(
        "skills",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("current_version", sa.Integer(), nullable=True),
        sa.Column("persona_scope", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_skills")),
        sa.UniqueConstraint("name", name="uq_skills_name"),
    )

    op.create_table(
        "skill_versions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("skill_id", sa.String(length=36), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="draft", nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("triggers", sa.JSON(), nullable=False),
        sa.Column("steps", sa.JSON(), nullable=False),
        sa.Column("tool_params", sa.JSON(), nullable=False),
        sa.Column("allowed_tools", sa.JSON(), nullable=True),
        sa.Column("body_markdown", sa.Text(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("source_proposal_id", sa.String(length=36), nullable=True),
        sa.Column("builder_run_id", sa.String(length=36), nullable=True),
        sa.Column("model_provider", sa.String(length=16), nullable=True),
        sa.Column("model_slug", sa.String(length=128), nullable=True),
        sa.Column("change_summary", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.CheckConstraint("version > 0", name=op.f("ck_skill_versions_version_positive")),
        sa.CheckConstraint(
            "status IN ('draft', 'testing', 'approved', 'rejected', 'superseded')",
            name=op.f("ck_skill_versions_status"),
        ),
        sa.CheckConstraint(
            "source IN ('agent', 'import', 'user_edit')", name=op.f("ck_skill_versions_source")
        ),
        sa.ForeignKeyConstraint(
            ["skill_id"],
            ["skills.id"],
            name=op.f("fk_skill_versions_skill_id_skills"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["source_proposal_id"],
            ["proposals.id"],
            name=op.f("fk_skill_versions_source_proposal_id_proposals"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["builder_run_id"],
            ["skill_builder_runs.id"],
            name=op.f("fk_skill_versions_builder_run_id_skill_builder_runs"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_skill_versions")),
        sa.UniqueConstraint("skill_id", "version", name="uq_skill_versions_skill_version"),
    )
    op.create_index("ix_skill_versions_status", "skill_versions", ["status"])

    op.create_table(
        "skill_examples",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("skill_version_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("ref_id", sa.String(length=36), nullable=False),
        sa.Column("caption", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('lesson', 'attachment', 'chart_snapshot')",
            name=op.f("ck_skill_examples_kind"),
        ),
        sa.ForeignKeyConstraint(
            ["skill_version_id"],
            ["skill_versions.id"],
            name=op.f("fk_skill_examples_skill_version_id_skill_versions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_skill_examples")),
    )
    op.create_index("ix_skill_examples_version", "skill_examples", ["skill_version_id"])

    op.create_table(
        "skill_test_runs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("skill_version_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="running", nullable=False),
        sa.Column("lessons_total", sa.Integer(), server_default="0", nullable=False),
        sa.Column("lessons_matched", sa.Integer(), server_default="0", nullable=False),
        sa.Column("lessons_passed", sa.Integer(), server_default="0", nullable=False),
        sa.Column("lessons_skipped", sa.Integer(), server_default="0", nullable=False),
        sa.Column("pass_rate", sa.Float(), nullable=True),
        sa.Column("previous_pass_rate", sa.Float(), nullable=True),
        sa.Column("tolerance", sa.JSON(), nullable=True),
        sa.Column("results", sa.JSON(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            "status IN ('running', 'finished', 'error')", name=op.f("ck_skill_test_runs_status")
        ),
        sa.ForeignKeyConstraint(
            ["skill_version_id"],
            ["skill_versions.id"],
            name=op.f("fk_skill_test_runs_skill_version_id_skill_versions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_skill_test_runs")),
    )
    op.create_index(
        "ix_skill_test_runs_version", "skill_test_runs", ["skill_version_id", "started_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_skill_test_runs_version", table_name="skill_test_runs")
    op.drop_table("skill_test_runs")
    op.drop_index("ix_skill_examples_version", table_name="skill_examples")
    op.drop_table("skill_examples")
    op.drop_index("ix_skill_versions_status", table_name="skill_versions")
    op.drop_table("skill_versions")
    op.drop_table("skills")
    op.drop_index("ix_skill_builder_runs_started", table_name="skill_builder_runs")
    op.drop_table("skill_builder_runs")
