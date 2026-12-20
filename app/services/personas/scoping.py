"""Persona scope of best practices, memories and skills.

Knowledge is shared by every persona unless it is scoped to one:

* ``best_practices.persona_scope`` and ``skills.persona_scope`` live on the
  rows themselves;
* a memory lives in Agno's table, so its scope is on its
  ``memory_links`` row (created here, with an empty chart scope, for a
  memory that has none yet).

Null means shared. Retrieval (app/services/learning/retrieval.py) and
skill selection (app/services/skills/loader.py) apply an item only when its
scope is null or equals the chat's persona id.
"""

from __future__ import annotations

from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import BestPractice, MemoryLink, Skill
from app.services.learning import scope as scope_mod
from app.services.personas import crud

KINDS: Final[tuple[str, ...]] = ("best_practice", "memory", "skill")
KIND_LABELS: Final[dict[str, str]] = {
    "best_practice": "Best practice",
    "memory": "Memory",
    "skill": "Skill",
}


def _memory_records(memory_store: Any) -> dict[str, str]:
    """{memory id: text} from the Agno store, or {} when it cannot be read."""
    if memory_store is None:
        return {}
    try:
        return {r.memory_id: r.memory for r in memory_store.list()}
    except Exception:
        return {}


def set_scope(
    db: Session,
    kind: str,
    item_id: str,
    persona_id: str | None,
    *,
    memory_store: Any = None,
) -> dict[str, Any]:
    """Scope one item to ``persona_id`` (None: share it with every persona). Commits."""
    if kind not in KINDS:
        raise crud.PersonaError("kind must be best_practice, memory or skill", field="kind")
    item_id = str(item_id or "").strip()[:64]
    if not item_id:
        raise crud.PersonaError("an item id is required", field="item_id")
    persona = crud.require_persona(db, persona_id) if persona_id else None
    scope_value = persona.id if persona is not None else None
    if kind == "best_practice":
        row = db.get(BestPractice, item_id)
        if row is None:
            raise crud.PersonaError("best practice not found", status=404)
        row.persona_scope = scope_value
        title = row.title
    elif kind == "skill":
        skill = db.get(Skill, item_id)
        if skill is None:
            raise crud.PersonaError("skill not found", status=404)
        skill.persona_scope = scope_value
        skill.updated_at = utcnow()
        title = skill.title
    else:
        link = db.get(MemoryLink, item_id)
        records = _memory_records(memory_store)
        if link is None:
            if memory_store is None or item_id not in records:
                raise crud.PersonaError("memory not found", status=404)
            link = MemoryLink(memory_id=item_id, scope=scope_mod.empty_scope(), created_at=utcnow())
            db.add(link)
        link.persona_scope = scope_value
        title = records.get(item_id, item_id)
    db.commit()
    return {
        "kind": kind,
        "id": item_id,
        "title": title,
        "persona_id": scope_value,
    }


def items(db: Session, *, memory_store: Any = None) -> list[dict[str, Any]]:
    """Every best practice, skill and memory with its persona scope, for the Personas page."""
    out: list[dict[str, Any]] = []
    for row in db.scalars(select(BestPractice).order_by(BestPractice.title)):
        out.append(
            {"kind": "best_practice", "id": row.id, "title": row.title, "scope": row.persona_scope}
        )
    for skill in db.scalars(select(Skill).order_by(Skill.title)):
        out.append(
            {"kind": "skill", "id": skill.id, "title": skill.title, "scope": skill.persona_scope}
        )
    links = {link.memory_id: link.persona_scope for link in db.scalars(select(MemoryLink))}
    for memory_id, text in sorted(_memory_records(memory_store).items(), key=lambda kv: kv[1]):
        title = text if len(text) <= 80 else text[:77].rstrip() + "..."
        out.append(
            {"kind": "memory", "id": memory_id, "title": title, "scope": links.get(memory_id)}
        )
    for item in out:
        item["kind_label"] = KIND_LABELS[item["kind"]]
    return out
