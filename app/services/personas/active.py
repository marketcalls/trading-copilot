"""The active persona of a chat session.

Each chat names its persona in ``chat_sessions.persona_id``. New chats are
stamped with the default persona when they are created
(app/db/repositories/chat.py), so changing the default later does not
change chats that already exist. A chat whose persona was deleted (the
column is cleared) or that predates personas uses the current default.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import ChatSession, Persona
from app.services.personas import crud
from app.services.personas.render import persona_instructions


@dataclass(frozen=True, slots=True)
class ActivePersona:
    """What a turn needs of its persona: id and name to record, the instruction parts."""

    id: str
    name: str
    instructions: tuple[str, ...]

    def trace(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "rendered": bool(self.instructions)}


def resolve(db: Session, persona_id: str | None) -> Persona:
    """The persona ``persona_id`` names, or the default when it is unset or gone."""
    return crud.get_persona(db, persona_id) or crud.default_persona(db)


def for_session(db: Session, session: ChatSession | None) -> Persona:
    return resolve(db, getattr(session, "persona_id", None))


def active_for_session(db: Session, session: ChatSession | None) -> ActivePersona:
    row = for_session(db, session)
    return ActivePersona(
        id=row.id, name=row.name, instructions=tuple(persona_instructions(row))
    )


def set_session_persona(
    db: Session, user_id: int, session_id: str, persona_id: str | None
) -> tuple[ChatSession, Persona]:
    """Point a chat at a persona (None means the default). Raises PersonaError."""
    session = db.get(ChatSession, session_id)
    if session is None or session.user_id != user_id:
        raise crud.PersonaError("chat not found", status=404)
    persona = crud.default_persona(db) if not persona_id else crud.require_persona(db, persona_id)
    session.persona_id = persona.id
    session.updated_at = utcnow()
    db.commit()
    return session, persona
