"""Queries for chat sessions, messages, tool results and blocks.

Every read is scoped to the owning user: a session id from a URL is only
honoured when it belongs to the caller.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import ChatBlock, ChatMessage, ChatSession, ChatToolResult

MAX_TITLE = 200
DEFAULT_TITLE = "New chat"


def new_id() -> str:
    return str(uuid.uuid4())


def clean_title(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return text[:MAX_TITLE] if text else DEFAULT_TITLE


def create_session(
    db: Session,
    user_id: int,
    *,
    title: Any = None,
    symbol: str | None = None,
    exchange: str | None = None,
) -> ChatSession:
    from app.services.personas.crud import default_persona

    now = utcnow()
    row = ChatSession(
        id=new_id(),
        user_id=user_id,
        title=clean_title(title),
        symbol=symbol,
        exchange=exchange,
        # New chats start with the default persona (Phase 9); stamping it
        # here keeps the chat's persona when the default changes later.
        persona_id=default_persona(db).id,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.commit()
    return row


def get_session(db: Session, user_id: int, session_id: str) -> ChatSession | None:
    row = db.get(ChatSession, session_id)
    if row is None or row.user_id != user_id:
        return None
    return row


def list_sessions(db: Session, user_id: int, *, limit: int = 100) -> Sequence[ChatSession]:
    stmt = (
        select(ChatSession)
        .where(ChatSession.user_id == user_id)
        .order_by(ChatSession.updated_at.desc(), ChatSession.id)
        .limit(limit)
    )
    return db.scalars(stmt).all()


def next_seq(db: Session, session_id: str) -> int:
    current = db.scalar(
        select(func.max(ChatMessage.seq)).where(ChatMessage.session_id == session_id)
    )
    return int(current or 0) + 1


def messages(db: Session, session_id: str) -> Sequence[ChatMessage]:
    stmt = (
        select(ChatMessage)
        .where(ChatMessage.session_id == session_id)
        .order_by(ChatMessage.seq, ChatMessage.id)
    )
    return db.scalars(stmt).all()


def blocks_for(db: Session, message_ids: Sequence[str]) -> dict[str, list[ChatBlock]]:
    if not message_ids:
        return {}
    stmt = (
        select(ChatBlock)
        .where(ChatBlock.message_id.in_(list(message_ids)))
        .order_by(ChatBlock.created_at, ChatBlock.id)
    )
    grouped: dict[str, list[ChatBlock]] = {}
    for row in db.scalars(stmt):
        grouped.setdefault(row.message_id, []).append(row)
    return grouped


def tool_results(db: Session, message_id: str) -> Sequence[ChatToolResult]:
    stmt = (
        select(ChatToolResult)
        .where(ChatToolResult.message_id == message_id)
        .order_by(ChatToolResult.id)
    )
    return db.scalars(stmt).all()


def get_block(db: Session, user_id: int, block_id: str) -> ChatBlock | None:
    """The block, only if its message belongs to one of ``user_id``'s sessions."""
    stmt = (
        select(ChatBlock)
        .join(ChatMessage, ChatMessage.id == ChatBlock.message_id)
        .join(ChatSession, ChatSession.id == ChatMessage.session_id)
        .where(ChatBlock.id == block_id, ChatSession.user_id == user_id)
    )
    return db.scalar(stmt)
