"""Chat answers record the context they were built from (visible range used).

The answer's trace already holds the chart identity and the chart state
version; this adds what the per-turn context actually used: the visible
range (and whether it came from the browser's live chart or the saved
chart state) and the windows of the OHLCV summaries.

Revision ID: 0007_chat_context_trace
Revises: 0006_chat
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0007_chat_context_trace"
down_revision: str | None = "0006_chat"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("chat_messages") as batch:
        batch.add_column(sa.Column("context_trace", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("chat_messages") as batch:
        batch.drop_column("context_trace")
