"""Phase 1 core tables.

users, app_settings, secrets, timeframes (forward compatible with Phase 2
custom timeframes), ohlcv_bars, ohlcv_coverage and fetch_log.

Revision ID: 0001_phase1_core
Revises:
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0001_phase1_core"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("username", sa.String(length=64), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_login_at", sa.DateTime(), nullable=True),
        sa.Column("failed_logins", sa.Integer(), server_default="0", nullable=False),
        sa.Column("locked_until", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("username", name=op.f("uq_users_username")),
    )

    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_app_settings")),
    )

    op.create_table(
        "secrets",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column("kid", sa.String(length=32), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_secrets")),
        sa.UniqueConstraint("name", name=op.f("uq_secrets_name")),
    )

    op.create_table(
        "timeframes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=16), nullable=False),
        sa.Column("display", sa.String(length=32), nullable=False),
        sa.Column("unit", sa.String(length=16), nullable=False),
        sa.Column("multiplier", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("base_code", sa.String(length=16), nullable=True),
        sa.Column("rule_json", sa.JSON(), nullable=True),
        sa.Column("session_anchor", sa.String(length=32), nullable=True),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("available", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("discovered_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "source IN ('broker', 'resampled', 'custom')", name=op.f("ck_timeframes_source")
        ),
        sa.CheckConstraint(
            "unit IN ('second', 'minute', 'hour', 'day', 'week', 'month', 'quarter', 'year')",
            name=op.f("ck_timeframes_unit"),
        ),
        sa.CheckConstraint("multiplier > 0", name=op.f("ck_timeframes_multiplier_positive")),
        sa.CheckConstraint(
            "source = 'broker' OR base_code IS NOT NULL",
            name=op.f("ck_timeframes_derived_has_base"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_timeframes")),
        sa.UniqueConstraint("code", name=op.f("uq_timeframes_code")),
    )

    op.create_table(
        "ohlcv_bars",
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("interval", sa.String(length=16), nullable=False),
        sa.Column("ts", sa.BigInteger(), nullable=False),
        sa.Column("open", sa.Float(), nullable=False),
        sa.Column("high", sa.Float(), nullable=False),
        sa.Column("low", sa.Float(), nullable=False),
        sa.Column("close", sa.Float(), nullable=False),
        sa.Column("volume", sa.Float(), server_default="0", nullable=False),
        sa.Column("oi", sa.Float(), server_default="0", nullable=False),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("symbol", "exchange", "interval", "ts", name=op.f("pk_ohlcv_bars")),
    )

    op.create_table(
        "ohlcv_coverage",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("interval", sa.String(length=16), nullable=False),
        sa.Column("start_ts", sa.BigInteger(), nullable=False),
        sa.Column("end_ts", sa.BigInteger(), nullable=False),
        sa.Column("is_final", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("end_ts >= start_ts", name=op.f("ck_ohlcv_coverage_range_order")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ohlcv_coverage")),
    )
    op.create_index(
        "ix_ohlcv_coverage_key",
        "ohlcv_coverage",
        ["symbol", "exchange", "interval", "start_ts"],
        unique=False,
    )

    op.create_table(
        "fetch_log",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("interval", sa.String(length=16), nullable=False),
        sa.Column("start_ts", sa.BigInteger(), nullable=False),
        sa.Column("end_ts", sa.BigInteger(), nullable=False),
        sa.Column("rows", sa.Integer(), server_default="0", nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("error_type", sa.String(length=32), nullable=True),
        sa.Column("duration_ms", sa.Integer(), server_default="0", nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fetch_log")),
    )
    op.create_index("ix_fetch_log_at", "fetch_log", ["at"], unique=False)
    op.create_index("ix_fetch_log_request_id", "fetch_log", ["request_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_fetch_log_request_id", table_name="fetch_log")
    op.drop_index("ix_fetch_log_at", table_name="fetch_log")
    op.drop_table("fetch_log")
    op.drop_index("ix_ohlcv_coverage_key", table_name="ohlcv_coverage")
    op.drop_table("ohlcv_coverage")
    op.drop_table("ohlcv_bars")
    op.drop_table("timeframes")
    op.drop_table("secrets")
    op.drop_table("app_settings")
    op.drop_table("users")
