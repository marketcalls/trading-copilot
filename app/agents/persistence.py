"""Writes of one chat turn: message rows, tool results, blocks, the final trace."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy.orm import Session

from app.agents.blocks import BlockRecord
from app.agents.results import StoredResult
from app.db.base import utcnow
from app.db.models import ChatBlock, ChatMessage, ChatSession, ChatToolResult
from app.db.repositories import chat as chat_repo

MAX_USER_TEXT: Final = 8000
TITLE_CHARS: Final = 60


@dataclass(slots=True)
class TurnRows:
    user_message_id: str
    message_id: str


def start_turn(
    db: Session,
    session: ChatSession,
    text: str,
    *,
    symbol: str,
    exchange: str,
    timeframe: str | None,
    image_attached: bool,
) -> TurnRows:
    """The user's message and an empty assistant message (status streaming)."""
    seq = chat_repo.next_seq(db, session.id)
    now = utcnow()
    user = ChatMessage(
        id=chat_repo.new_id(),
        session_id=session.id,
        seq=seq,
        role="user",
        status="complete",
        content=text[:MAX_USER_TEXT],
        image_attached=image_attached,
        chart_symbol=symbol,
        chart_exchange=exchange,
        chart_timeframe=timeframe,
        created_at=now,
        completed_at=now,
    )
    assistant = ChatMessage(
        id=chat_repo.new_id(),
        session_id=session.id,
        seq=seq + 1,
        role="assistant",
        status="streaming",
        content="",
        image_attached=False,
        chart_symbol=symbol,
        chart_exchange=exchange,
        chart_timeframe=timeframe,
        created_at=now,
    )
    if session.title == chat_repo.DEFAULT_TITLE and text.strip():
        session.title = chat_repo.clean_title(text[:TITLE_CHARS])
    session.symbol, session.exchange = symbol, exchange
    session.updated_at = now
    db.add_all([user, assistant])
    db.commit()
    return TurnRows(user_message_id=user.id, message_id=assistant.id)


def result_writer(db: Session, message_id: str) -> Callable[[StoredResult], None]:
    """A ToolResultStore persist hook writing each result as it is stored."""

    def write(stored: StoredResult) -> None:
        db.add(
            ChatToolResult(
                message_id=message_id,
                result_id=stored.result_id,
                tool=stored.tool,
                args=stored.args,
                ok=stored.ok,
                summary=stored.summary,
                data=stored.data,
                truncated=stored.truncated,
                created_at=utcnow(),
            )
        )
        db.commit()

    return write


def block_writer(db: Session, message_id: str) -> Callable[[BlockRecord], str]:
    """A save_block hook: the block is committed before its SSE event goes out,
    so the browser can fetch it at once."""

    def write(record: BlockRecord) -> str:
        row = ChatBlock(
            id=chat_repo.new_id(),
            message_id=message_id,
            kind=record.kind,
            title=record.title,
            spec=record.spec,
            payload=record.payload,
            created_at=utcnow(),
        )
        db.add(row)
        db.commit()
        return row.id

    return write


@dataclass(slots=True)
class TurnOutcome:
    status: str
    content: str = ""
    facts: list[dict[str, Any]] | None = None
    interpretation: str | None = None
    confidence: str | None = None
    applied: dict[str, Any] | None = None
    annotations: dict[str, Any] | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    error: dict[str, Any] | None = None
    provider: str | None = None
    slug: str | None = None
    run_id: str | None = None
    timeframe: str | None = None
    chart_state_version: int | None = None
    image_sent: bool = False
    usage: dict[str, Any] | None = None
    latency_ms: int | None = None
    context_trace: dict[str, Any] | None = None
    # Phase 9: the persona that shaped the answer and the agent that wrote it.
    persona_id: str | None = None
    agent: str | None = None


def finish_turn(db: Session, message_id: str, outcome: TurnOutcome) -> ChatMessage | None:
    row = db.get(ChatMessage, message_id)
    if row is None:
        return None
    row.status = outcome.status
    row.content = outcome.content
    row.facts = outcome.facts
    row.interpretation = outcome.interpretation
    row.confidence = outcome.confidence
    row.applied = outcome.applied
    row.annotations = outcome.annotations
    row.tool_calls = outcome.tool_calls
    row.warnings = outcome.warnings or None
    row.error = outcome.error
    row.model_provider = outcome.provider
    row.model_slug = outcome.slug
    row.run_id = outcome.run_id
    if outcome.timeframe:
        row.chart_timeframe = outcome.timeframe
    row.chart_state_version = outcome.chart_state_version
    row.image_attached = outcome.image_sent
    row.usage = outcome.usage
    row.latency_ms = outcome.latency_ms
    row.context_trace = outcome.context_trace
    if outcome.persona_id:
        row.persona_id = outcome.persona_id
    if outcome.agent:
        row.agent = outcome.agent
    row.completed_at = utcnow()
    db.commit()
    return row


def last_result_number(db: Session, session_id: str) -> int:
    """The highest ``tr_<n>`` the chat session has used so far (0 for none).

    Result ids are numbered per session so an id replayed from an earlier
    turn can never name a result of the current one (app/agents/results.py).
    """
    from sqlalchemy import select

    from app.agents.results import result_number

    ids = db.scalars(
        select(ChatToolResult.result_id)
        .join(ChatMessage, ChatMessage.id == ChatToolResult.message_id)
        .where(ChatMessage.session_id == session_id)
    )
    return max((n for n in (result_number(i) for i in ids) if n is not None), default=0)


INTERRUPTED: Final = {
    "code": "interrupted",
    "text": "The server stopped while this answer was being written.",
}


def sweep_interrupted(db: Session) -> int:
    """Mark answers left 'streaming' by a stop or crash of the server as errors.

    Runs at startup, when no turn can be running yet: any 'streaming' row is
    an answer whose task died with the old process. Returns how many.
    """
    from sqlalchemy import select

    rows = db.scalars(select(ChatMessage).where(ChatMessage.status == "streaming")).all()
    for row in rows:
        row.status = "error"
        row.error = dict(INTERRUPTED)
        row.completed_at = utcnow()
    if rows:
        db.commit()
    return len(rows)
