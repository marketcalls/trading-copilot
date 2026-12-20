"""Indicator catalogue: the indicators table.

One row per public method of openalgo.ta, rebuilt at startup from the SDK
signatures and app/data/indicator_meta.json. The CHECK lists are frozen
copies of app.db.models.indicator.INDICATOR_CATEGORIES and INDICATOR_PLOTS.

Revision ID: 0003_indicators
Revises: 0002_session_epoch
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003_indicators"
down_revision: str | None = "0002_session_epoch"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "indicators",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("display_name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("plot", sa.String(length=16), nullable=False),
        sa.Column("inputs_json", sa.JSON(), nullable=False),
        sa.Column("params_json", sa.JSON(), nullable=False),
        sa.Column("outputs_json", sa.JSON(), nullable=False),
        sa.Column("meta_json", sa.JSON(), nullable=False),
        sa.Column("warmup_default", sa.Integer(), server_default="0", nullable=False),
        sa.Column("available", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("unavailable_reason", sa.Text(), nullable=True),
        sa.Column("sdk_version", sa.String(length=32), nullable=False),
        sa.Column("built_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "category IN ('trend', 'momentum', 'volatility', 'volume', 'oscillators', "
            "'directional', 'statistics', 'price_transform', 'helpers')",
            name=op.f("ck_indicators_category"),
        ),
        sa.CheckConstraint("plot IN ('overlay', 'pane')", name=op.f("ck_indicators_plot")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_indicators")),
        sa.UniqueConstraint("name", name=op.f("uq_indicators_name")),
    )


def downgrade() -> None:
    op.drop_table("indicators")
