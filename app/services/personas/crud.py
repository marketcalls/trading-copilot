"""Create, read, update and delete personas; the default persona.

Invariants kept here (the database cannot express them without a table
rebuild, see app/db/models/persona.py):

* exactly one persona is the default. :func:`default_persona` repairs a
  database without one (it re-creates the seeded default when the table is
  empty), and :func:`set_default` moves the flag in one transaction;
* names are unique ignoring case and spacing;
* the default persona cannot be deleted, and nor can the last one;
* deleting a persona clears every reference to it: chats that used it go
  back to the default persona, and best practices, memories and skills
  scoped to it become shared by every persona (the count is returned so
  the page can say so).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import BestPractice, ChatSession, MemoryLink, Persona, Skill
from app.db.models.persona import DEFAULT_PERSONA_ID
from app.services.personas.model import PersonaIn

DEFAULT_NAME = "Analyst (default)"
DEFAULT_ROLE = "Chart analysis partner"


class PersonaError(ValueError):
    """A persona request that breaks a rule (HTTP 400, or 404/409 by ``status``)."""

    def __init__(self, message: str, status: int = 400, field: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.field = field


@dataclass(slots=True)
class DeleteResult:
    """What deleting a persona changed besides the row itself."""

    sessions: int = 0
    unscoped: dict[str, int] = field(default_factory=dict)


def _name_key(name: str) -> str:
    return " ".join(name.split()).casefold()


def to_dict(row: Persona) -> dict[str, Any]:
    focus = row.focus if isinstance(row.focus, dict) else {}
    return {
        "id": row.id,
        "name": row.name,
        "role": row.role or "",
        "tone": row.tone,
        "verbosity": row.verbosity,
        "risk_stance": row.risk_stance,
        "focus": {
            "markets": [str(v) for v in focus.get("markets") or []],
            "styles": [str(v) for v in focus.get("styles") or []],
        },
        "always_rules": [str(v) for v in row.always_rules or []],
        "never_rules": [str(v) for v in row.never_rules or []],
        "output_format": row.output_format,
        "is_default": bool(row.is_default),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def list_personas(db: Session) -> list[Persona]:
    """Every persona, the default first, then by name."""
    default_persona(db)
    rows = db.scalars(select(Persona)).all()
    return sorted(rows, key=lambda r: (not r.is_default, r.name.casefold()))


def get_persona(db: Session, persona_id: str | None) -> Persona | None:
    if not persona_id:
        return None
    return db.get(Persona, str(persona_id)[:36])


def require_persona(db: Session, persona_id: str | None) -> Persona:
    row = get_persona(db, persona_id)
    if row is None:
        raise PersonaError("persona not found", status=404)
    return row


def _seed(db: Session) -> Persona:
    now = utcnow()
    row = Persona(
        id=DEFAULT_PERSONA_ID if db.get(Persona, DEFAULT_PERSONA_ID) is None else str(uuid.uuid4()),
        name=DEFAULT_NAME if _name_taken(db, DEFAULT_NAME) is None else f"{DEFAULT_NAME} 2",
        role=DEFAULT_ROLE,
        tone="neutral",
        verbosity="balanced",
        risk_stance="balanced",
        focus={"markets": [], "styles": []},
        always_rules=[],
        never_rules=[],
        output_format="structured_brief",
        is_default=True,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.commit()
    return row


def default_persona(db: Session) -> Persona:
    """The default persona; repairs a table with none (or more than one) default."""
    defaults = db.scalars(
        select(Persona).where(Persona.is_default.is_(True)).order_by(Persona.created_at)
    ).all()
    if len(defaults) == 1:
        return defaults[0]
    if len(defaults) > 1:
        # Keep the oldest; a second default can only come from a manual edit.
        for extra in defaults[1:]:
            extra.is_default = False
        db.commit()
        return defaults[0]
    seeded = db.get(Persona, DEFAULT_PERSONA_ID)
    oldest = seeded or db.scalars(select(Persona).order_by(Persona.created_at)).first()
    if oldest is None:
        return _seed(db)
    oldest.is_default = True
    db.commit()
    return oldest


def _name_taken(db: Session, name: str, *, exclude: str | None = None) -> Persona | None:
    key = _name_key(name)
    for row in db.scalars(select(Persona)):
        if row.id != exclude and _name_key(row.name) == key:
            return row
    return None


def _apply(row: Persona, data: PersonaIn) -> None:
    row.name = data.name
    row.role = data.role
    row.tone = data.tone
    row.verbosity = data.verbosity
    row.risk_stance = data.risk_stance
    row.focus = data.focus
    row.always_rules = list(data.always_rules)
    row.never_rules = list(data.never_rules)
    row.output_format = data.output_format


def create_persona(db: Session, data: PersonaIn, *, make_default: bool = False) -> Persona:
    if _name_taken(db, data.name) is not None:
        raise PersonaError("a persona with this name already exists", status=409, field="name")
    now = utcnow()
    row = Persona(id=str(uuid.uuid4()), is_default=False, created_at=now, updated_at=now)
    _apply(row, data)
    db.add(row)
    db.commit()
    if make_default:
        set_default(db, row.id)
    return row


def update_persona(db: Session, persona_id: str, data: PersonaIn) -> Persona:
    row = require_persona(db, persona_id)
    if _name_taken(db, data.name, exclude=row.id) is not None:
        raise PersonaError("a persona with this name already exists", status=409, field="name")
    _apply(row, data)
    row.updated_at = utcnow()
    db.commit()
    return row


def set_default(db: Session, persona_id: str) -> Persona:
    """Make ``persona_id`` the default (new chats start with it)."""
    row = require_persona(db, persona_id)
    db.execute(update(Persona).where(Persona.id != row.id).values(is_default=False))
    row.is_default = True
    row.updated_at = utcnow()
    db.commit()
    return row


def scoped_counts(db: Session, persona_id: str) -> dict[str, int]:
    """How many best practices, memories and skills are scoped to ``persona_id``."""

    def count(column: Any) -> int:
        return int(db.scalar(select(func.count()).where(column == persona_id)) or 0)

    return {
        "best_practices": count(BestPractice.persona_scope),
        "memories": count(MemoryLink.persona_scope),
        "skills": count(Skill.persona_scope),
    }


def describe_counts(counts: dict[str, int]) -> str:
    """ "1 best practice, 2 memories and 1 skill": the non-zero scoped counts in words."""
    words = {
        "best_practices": ("best practice", "best practices"),
        "memories": ("memory", "memories"),
        "skills": ("skill", "skills"),
    }
    parts = [
        f"{n} {words[key][0] if n == 1 else words[key][1]}"
        for key, n in counts.items()
        if n and key in words
    ]
    if len(parts) > 1:
        return ", ".join(parts[:-1]) + " and " + parts[-1]
    return parts[0] if parts else "nothing"


def delete_persona(db: Session, persona_id: str, *, share_scoped: bool = False) -> DeleteResult:
    """Delete a persona that is not the default and clear every reference to it.

    Knowledge scoped to the persona was scoped to keep it out of the other
    personas' chats. Deleting the persona would make it shared by every
    persona, so by default the delete is refused while anything is scoped
    to it (the user re-scopes those items first, on the persona's page).
    ``share_scoped`` is the explicit choice to delete anyway and share them.
    """
    row = require_persona(db, persona_id)
    if row.is_default:
        raise PersonaError(
            "the default persona cannot be deleted; make another persona the default first",
            status=409,
        )
    if int(db.scalar(select(func.count()).select_from(Persona)) or 0) <= 1:
        raise PersonaError("the last persona cannot be deleted", status=409)
    counts = scoped_counts(db, row.id)
    if sum(counts.values()) and not share_scoped:
        raise PersonaError(
            f"{describe_counts(counts)} {'is' if sum(counts.values()) == 1 else 'are'} scoped "
            "to this persona; deleting it would share them with every persona. Remove or "
            "re-scope them on its page first, or choose Delete and share",
            status=409,
        )
    result = DeleteResult(unscoped=counts)
    sessions = db.execute(
        update(ChatSession).where(ChatSession.persona_id == row.id).values(persona_id=None)
    )
    result.sessions = int(getattr(sessions, "rowcount", 0) or 0)
    for model in (BestPractice, MemoryLink, Skill):
        db.execute(
            update(model).where(model.persona_scope == row.id).values(persona_scope=None)  # type: ignore[attr-defined]
        )
    db.delete(row)
    db.commit()
    return result
