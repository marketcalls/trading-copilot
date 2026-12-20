"""Language models: discovered model lists and model use traceability.

The CHECK lists are frozen copies of the constants in app/db/models/llm.py
(migrations must stay snapshots even if those lists grow later).

Revision ID: 0005_llm_models
Revises: 0004_charts
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005_llm_models"
down_revision: str | None = "0004_charts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PROVIDERS = "provider IN ('chatgpt_plan', 'openai_key')"


def upgrade() -> None:
    op.create_table(
        "llm_models",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=16), nullable=False),
        sa.Column("slug", sa.String(length=128), nullable=False),
        sa.Column("display_name", sa.String(length=128), nullable=False),
        sa.Column("server_order", sa.Integer(), nullable=False),
        sa.Column("listed", sa.Boolean(), nullable=False),
        sa.Column("supports_vision", sa.Boolean(), nullable=True),
        sa.Column("supports_tools", sa.Boolean(), nullable=True),
        sa.Column("supports_reasoning", sa.Boolean(), nullable=True),
        sa.Column("context_length", sa.Integer(), nullable=True),
        sa.Column("capability_source", sa.String(length=8), nullable=False),
        sa.Column("vision_probe", sa.String(length=8), nullable=False),
        sa.Column("probed_at", sa.DateTime(), nullable=True),
        sa.Column("probe_note", sa.String(length=300), nullable=True),
        sa.Column("last_test_ok", sa.Boolean(), nullable=True),
        sa.Column("last_test_at", sa.DateTime(), nullable=True),
        sa.Column("last_test_latency_ms", sa.Integer(), nullable=True),
        sa.Column("last_test_note", sa.String(length=300), nullable=True),
        sa.Column("first_seen", sa.DateTime(), nullable=False),
        sa.Column("last_seen", sa.DateTime(), nullable=False),
        sa.CheckConstraint(_PROVIDERS, name=op.f("ck_llm_models_provider")),
        sa.CheckConstraint(
            "capability_source IN ('curated', 'probe', 'unknown')",
            name=op.f("ck_llm_models_capability_source"),
        ),
        sa.CheckConstraint(
            "vision_probe IN ('passed', 'failed', 'unknown')",
            name=op.f("ck_llm_models_vision_probe"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_llm_models")),
        sa.UniqueConstraint("provider", "slug", name="uq_llm_models_provider_slug"),
    )
    op.create_index("ix_llm_models_provider_listed", "llm_models", ["provider", "listed"])

    op.create_table(
        "model_uses",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("output_kind", sa.String(length=32), nullable=False),
        sa.Column("output_id", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=16), nullable=False),
        sa.Column("slug", sa.String(length=128), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("reasoning_tokens", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(_PROVIDERS, name=op.f("ck_model_uses_provider")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_model_uses")),
    )
    op.create_index("ix_model_uses_output", "model_uses", ["output_kind", "output_id"])


def downgrade() -> None:
    op.drop_index("ix_model_uses_output", table_name="model_uses")
    op.drop_table("model_uses")
    op.drop_index("ix_llm_models_provider_listed", table_name="llm_models")
    op.drop_table("llm_models")
