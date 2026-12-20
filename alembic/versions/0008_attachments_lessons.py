"""Image attachments, the agent's image readings, lessons and Teach mode.

One migration for the whole Phase 6 schema: ``attachments`` (uploaded
images with their stored files, captions and chart links), ``image_readings``
(the Analyst's structured reading of an image), ``lessons``,
``lesson_items`` and ``lesson_attachments`` (the learning loop's Capture
step), and ``chat_sessions.teach_mode``. The models document every column
(app/db/models/attachment.py and app/db/models/lesson.py).

The CHECK lists are frozen copies of the constants in
app/db/models/lesson.py (migrations must stay snapshots even if those lists
grow later).

Revision ID: 0008_attachments_lessons
Revises: 0007_chat_context_trace
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0008_attachments_lessons"
down_revision: str | None = "0007_chat_context_trace"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("chat_sessions") as batch:
        batch.add_column(
            sa.Column("teach_mode", sa.Boolean(), server_default="0", nullable=False)
        )

    # Lessons first: attachments.lesson_id refers to them.
    op.create_table(
        "lessons",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=True),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="open", nullable=False),
        sa.Column("important", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("teach", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=True),
        sa.Column("exchange", sa.String(length=16), nullable=True),
        sa.Column("timeframe", sa.String(length=16), nullable=True),
        sa.Column("chart_state", sa.JSON(), nullable=True),
        sa.Column("chart_state_version", sa.Integer(), nullable=True),
        sa.Column("agent_message_id", sa.String(length=36), nullable=True),
        sa.Column("user_message_ids", sa.JSON(), nullable=True),
        sa.Column("explanation", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('open', 'reviewed', 'archived')", name=op.f("ck_lessons_status")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_lessons_user_id_users"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["chat_sessions.id"],
            name=op.f("fk_lessons_session_id_chat_sessions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["agent_message_id"],
            ["chat_messages.id"],
            name=op.f("fk_lessons_agent_message_id_chat_messages"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lessons")),
    )
    op.create_index("ix_lessons_user_updated", "lessons", ["user_id", "updated_at"])

    op.create_table(
        "attachments",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("message_id", sa.String(length=36), nullable=True),
        sa.Column("lesson_id", sa.String(length=36), nullable=True),
        sa.Column("path", sa.String(length=255), nullable=False),
        sa.Column("thumbnail_path", sa.String(length=255), nullable=False),
        sa.Column("llm_path", sa.String(length=255), nullable=False),
        sa.Column("mime", sa.String(length=32), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("original_name", sa.String(length=120), nullable=True),
        sa.Column("caption", sa.Text(), nullable=True),
        sa.Column("symbol", sa.String(length=64), nullable=True),
        sa.Column("exchange", sa.String(length=16), nullable=True),
        sa.Column("timeframe", sa.String(length=16), nullable=True),
        sa.Column("range_from", sa.Integer(), nullable=True),
        sa.Column("range_to", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_attachments_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["message_id"],
            ["chat_messages.id"],
            name=op.f("fk_attachments_message_id_chat_messages"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["lesson_id"],
            ["lessons.id"],
            name=op.f("fk_attachments_lesson_id_lessons"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_attachments")),
    )
    op.create_index("ix_attachments_user_created", "attachments", ["user_id", "created_at"])
    op.create_index("ix_attachments_message", "attachments", ["message_id"])
    op.create_index("ix_attachments_sha256", "attachments", ["sha256"])

    op.create_table(
        "image_readings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("attachment_id", sa.String(length=36), nullable=False),
        sa.Column("message_id", sa.String(length=36), nullable=True),
        sa.Column("markings", sa.JSON(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("model", sa.String(length=160), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["attachment_id"],
            ["attachments.id"],
            name=op.f("fk_image_readings_attachment_id_attachments"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["message_id"],
            ["chat_messages.id"],
            name=op.f("fk_image_readings_message_id_chat_messages"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_image_readings")),
    )
    op.create_index("ix_image_readings_attachment", "image_readings", ["attachment_id", "id"])

    op.create_table(
        "lesson_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("lesson_id", sa.String(length=36), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("annotation_id", sa.String(length=36), nullable=True),
        sa.Column("event_id", sa.Integer(), nullable=True),
        sa.Column("message_id", sa.String(length=36), nullable=True),
        sa.Column("before", sa.JSON(), nullable=True),
        sa.Column("after", sa.JSON(), nullable=True),
        sa.Column("diff", sa.JSON(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('accept', 'reject', 'edit', 'chat_revision', 'note', 'image')",
            name=op.f("ck_lesson_items_kind"),
        ),
        sa.ForeignKeyConstraint(
            ["lesson_id"],
            ["lessons.id"],
            name=op.f("fk_lesson_items_lesson_id_lessons"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["annotation_id"],
            ["annotations.id"],
            name=op.f("fk_lesson_items_annotation_id_annotations"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["annotation_events.id"],
            name=op.f("fk_lesson_items_event_id_annotation_events"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["message_id"],
            ["chat_messages.id"],
            name=op.f("fk_lesson_items_message_id_chat_messages"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lesson_items")),
    )
    op.create_index("ix_lesson_items_lesson", "lesson_items", ["lesson_id", "id"])
    op.create_index("ix_lesson_items_annotation", "lesson_items", ["annotation_id"])

    op.create_table(
        "lesson_attachments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("lesson_id", sa.String(length=36), nullable=False),
        sa.Column("attachment_id", sa.String(length=36), nullable=False),
        sa.Column("caption", sa.Text(), nullable=True),
        sa.Column("agent_reading_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["lesson_id"],
            ["lessons.id"],
            name=op.f("fk_lesson_attachments_lesson_id_lessons"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["attachment_id"],
            ["attachments.id"],
            name=op.f("fk_lesson_attachments_attachment_id_attachments"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["agent_reading_id"],
            ["image_readings.id"],
            name=op.f("fk_lesson_attachments_agent_reading_id_image_readings"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lesson_attachments")),
        sa.UniqueConstraint(
            "lesson_id", "attachment_id", name="uq_lesson_attachments_lesson_image"
        ),
    )


def downgrade() -> None:
    op.drop_table("lesson_attachments")
    op.drop_index("ix_lesson_items_annotation", table_name="lesson_items")
    op.drop_index("ix_lesson_items_lesson", table_name="lesson_items")
    op.drop_table("lesson_items")
    op.drop_index("ix_image_readings_attachment", table_name="image_readings")
    op.drop_table("image_readings")
    op.drop_index("ix_attachments_sha256", table_name="attachments")
    op.drop_index("ix_attachments_message", table_name="attachments")
    op.drop_index("ix_attachments_user_created", table_name="attachments")
    op.drop_table("attachments")
    op.drop_index("ix_lessons_user_updated", table_name="lessons")
    op.drop_table("lessons")
    with op.batch_alter_table("chat_sessions") as batch:
        batch.drop_column("teach_mode")
