"""Server-side session revocation: users.session_epoch.

Sessions are signed cookies. Each one carries the epoch that was current at
login; logout increments it, so every cookie issued before (including copies
taken from the browser profile) stops validating.

Revision ID: 0002_session_epoch
Revises: 0001_phase1_core
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002_session_epoch"
down_revision: str | None = "0001_phase1_core"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(
            sa.Column("session_epoch", sa.Integer(), server_default="0", nullable=False)
        )


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_column("session_epoch")
