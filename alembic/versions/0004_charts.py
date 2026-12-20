"""Charts: chart state, annotations with their events, chart indicators, symbols.

The CHECK lists are frozen copies of the constants in
app/db/models/annotation.py and app/db/models/chart.py (migrations must stay
snapshots even if those lists grow later).

Revision ID: 0004_charts
Revises: 0003_indicators
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004_charts"
down_revision: str | None = "0003_indicators"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chart_states",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("timeframe", sa.String(length=16), nullable=False),
        sa.Column("layout", sa.String(length=16), server_default="single", nullable=False),
        sa.Column("visible_from", sa.BigInteger(), nullable=True),
        sa.Column("visible_to", sa.BigInteger(), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "layout IN ('single', 'topdown_tabs', 'topdown_grid')",
            name=op.f("ck_chart_states_layout"),
        ),
        sa.CheckConstraint("version > 0", name=op.f("ck_chart_states_version_positive")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_chart_states_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chart_states")),
        sa.UniqueConstraint("user_id", "symbol", "exchange", name="uq_chart_states_series"),
    )

    op.create_table(
        "annotations",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("timeframe", sa.String(length=16), nullable=False),
        sa.Column("tool", sa.String(length=16), nullable=False),
        sa.Column("semantic", sa.String(length=32), nullable=False),
        sa.Column("author", sa.String(length=8), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("points", sa.JSON(), nullable=False),
        sa.Column("label", sa.String(length=200), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("visible_on", sa.JSON(), nullable=True),
        sa.Column("source", sa.JSON(), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            "tool IN ('zone', 'trendline', 'ray', 'hline', 'vline', 'text', 'swing')",
            name=op.f("ck_annotations_tool"),
        ),
        sa.CheckConstraint("author IN ('human', 'agent')", name=op.f("ck_annotations_author")),
        sa.CheckConstraint(
            "status IN ('proposed', 'accepted', 'rejected', 'edited')",
            name=op.f("ck_annotations_status"),
        ),
        sa.CheckConstraint("version > 0", name=op.f("ck_annotations_version_positive")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_annotations_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_annotations")),
    )
    op.create_index(
        "ix_annotations_series",
        "annotations",
        ["user_id", "symbol", "exchange", "timeframe"],
        unique=False,
    )

    op.create_table(
        "annotation_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("annotation_id", sa.String(length=36), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("actor", sa.String(length=8), nullable=False),
        sa.Column("before", sa.JSON(), nullable=True),
        sa.Column("after", sa.JSON(), nullable=True),
        sa.Column("diff", sa.JSON(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('proposed', 'accepted', 'rejected', 'edited', 'deleted', 'restored')",
            name=op.f("ck_annotation_events_kind"),
        ),
        sa.CheckConstraint(
            "actor IN ('human', 'agent')", name=op.f("ck_annotation_events_actor")
        ),
        sa.ForeignKeyConstraint(
            ["annotation_id"],
            ["annotations.id"],
            name=op.f("fk_annotation_events_annotation_id_annotations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_annotation_events")),
    )
    op.create_index(
        "ix_annotation_events_annotation",
        "annotation_events",
        ["annotation_id", "id"],
        unique=False,
    )

    op.create_table(
        "chart_indicators",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("scope_timeframe", sa.String(length=16), nullable=True),
        sa.Column("author", sa.String(length=8), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "author IN ('human', 'agent')", name=op.f("ck_chart_indicators_author")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_chart_indicators_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chart_indicators")),
    )
    op.create_index(
        "ix_chart_indicators_series",
        "chart_indicators",
        ["user_id", "symbol", "exchange"],
        unique=False,
    )

    op.create_table(
        "symbols",
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("tick_size", sa.Float(), nullable=True),
        sa.Column("lot_size", sa.Integer(), nullable=True),
        sa.Column("name", sa.String(length=128), nullable=True),
        sa.Column("instrument_type", sa.String(length=32), nullable=True),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("symbol", "exchange", name=op.f("pk_symbols")),
    )


def downgrade() -> None:
    op.drop_table("symbols")
    op.drop_index("ix_chart_indicators_series", table_name="chart_indicators")
    op.drop_table("chart_indicators")
    op.drop_index("ix_annotation_events_annotation", table_name="annotation_events")
    op.drop_table("annotation_events")
    op.drop_index("ix_annotations_series", table_name="annotations")
    op.drop_table("annotations")
    op.drop_table("chart_states")
