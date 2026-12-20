"""Approved memories, stored in Agno's memory table through MemoryManager.

docs/phase0-research.md b4: Agno's automatic memory (``update_memory_on_run``,
``enable_agentic_memory``) writes without any staging, so it is never turned
on. A memory is written only here, only after the user approved a proposal
or edited a memory on the Learning page, with the documented manager API:
``add_user_memory``, ``replace_user_memory`` and ``delete_user_memory``,
always under the one fixed user id (a missing id would fall back to
"default").

MemoryManager swallows database errors (it logs and returns a status
string), so every write is read back: a write that did not land raises
:class:`MemoryStoreError` instead of reporting success.

Agno has no column for a scope or the proposal a memory came from; the
``memory_links`` table in the app database keeps those, keyed by Agno's
memory id. The module-level functions below keep the two in step.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from agno.db.base import BaseDb
from agno.db.schemas import UserMemory
from agno.memory.manager import MemoryManager
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.analyst import AGNO_USER_ID, agno_db
from app.db.base import utcnow
from app.db.models import MemoryLink
from app.services.learning import scope as scope_mod
from app.services.lessons.text import clean_text

MAX_MEMORY_CHARS: Final = 500
MAX_TOPICS: Final = 8
_TOPIC: Final = re.compile(r"^[a-z0-9][a-z0-9 _-]{0,39}$")


class MemoryStoreError(RuntimeError):
    """A memory write did not land in Agno's table."""


class MemoryNotFoundError(LookupError):
    """No memory with that id for the local user."""


class MemoryValidationError(ValueError):
    """Memory text or topics that cannot be stored."""


@dataclass(slots=True)
class MemoryRecord:
    memory_id: str
    memory: str
    topics: list[str] = field(default_factory=list)
    created_at: int | None = None
    updated_at: int | None = None

    @property
    def version(self) -> int:
        """Memories are not versioned by Agno; the last write time pins the text."""
        return int(self.updated_at or self.created_at or 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.memory_id,
            "memory": self.memory,
            "topics": list(self.topics),
            "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at or self.created_at),
            "version": self.version,
        }


def _iso(epoch: int | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(int(epoch), tz=UTC).isoformat()


def clean_memory(text: Any) -> str:
    """One line of memory text, validated. Raises MemoryValidationError."""
    cleaned = clean_text(text, MAX_MEMORY_CHARS + 1).replace("\n", " ").strip()
    if len(cleaned) < 3:
        raise MemoryValidationError("a memory needs at least a few words")
    if len(cleaned) > MAX_MEMORY_CHARS:
        raise MemoryValidationError(f"a memory is at most {MAX_MEMORY_CHARS} characters")
    return cleaned


def clean_topics(topics: Any) -> list[str]:
    """Lower-case short topics, deduplicated in order. Raises MemoryValidationError."""
    if topics is None:
        return []
    if isinstance(topics, str):
        topics = [topics]
    if not isinstance(topics, Iterable) or isinstance(topics, Mapping):
        raise MemoryValidationError("topics must be a list of short words")
    out: list[str] = []
    for raw in topics:
        topic = " ".join(str(raw).strip().lower().split())
        if not topic:
            continue
        if not _TOPIC.match(topic):
            raise MemoryValidationError(f"topic {raw!r} must be a short word or phrase")
        if topic not in out:
            out.append(topic)
    if len(out) > MAX_TOPICS:
        raise MemoryValidationError(f"at most {MAX_TOPICS} topics")
    return out


def _record(memory: UserMemory) -> MemoryRecord:
    return MemoryRecord(
        memory_id=str(memory.memory_id),
        memory=memory.memory,
        topics=list(memory.topics or []),
        created_at=memory.created_at,
        updated_at=memory.updated_at,
    )


class MemoryStore:
    """Agno memories of the local user (add, replace, delete, get, list)."""

    def __init__(self, db: BaseDb, user_id: str = AGNO_USER_ID) -> None:
        self.user_id = user_id
        # No model: the manager is used only for its storage API, never for
        # model-driven extraction (plan models are streaming only anyway).
        self.manager = MemoryManager(db=db)

    def add(self, memory: str, topics: Sequence[str] | None = None) -> MemoryRecord:
        text, cleaned_topics = clean_memory(memory), clean_topics(topics)
        memory_id = self.manager.add_user_memory(
            UserMemory(memory=text, topics=cleaned_topics or None), user_id=self.user_id
        )
        stored = self.get(memory_id) if memory_id else None
        if stored is None or stored.memory != text:
            raise MemoryStoreError("the memory could not be saved")
        return stored

    def replace(
        self, memory_id: str, memory: str, topics: Sequence[str] | None = None
    ) -> MemoryRecord:
        current = self.get(memory_id)
        if current is None:
            raise MemoryNotFoundError("memory not found")
        text, cleaned_topics = clean_memory(memory), clean_topics(topics)
        # Agno's upsert keeps the stored created_at and stamps updated_at.
        self.manager.replace_user_memory(
            memory_id,
            UserMemory(memory=text, topics=cleaned_topics or None, created_at=current.created_at),
            user_id=self.user_id,
        )
        stored = self.get(memory_id)
        if stored is None or stored.memory != text:
            raise MemoryStoreError("the memory could not be updated")
        return stored

    def delete(self, memory_id: str) -> None:
        if self.get(memory_id) is None:
            raise MemoryNotFoundError("memory not found")
        self.manager.delete_user_memory(memory_id, user_id=self.user_id)
        if self.get(memory_id) is not None:
            raise MemoryStoreError("the memory could not be deleted")

    def get(self, memory_id: str) -> MemoryRecord | None:
        found = self.manager.get_user_memory(memory_id, user_id=self.user_id)
        return _record(found) if found is not None else None

    def list(self) -> list[MemoryRecord]:
        """Every memory of the local user, newest change first (ties by id)."""
        rows = self.manager.get_user_memories(user_id=self.user_id) or []
        records = [_record(m) for m in rows if m.memory_id]
        return sorted(records, key=lambda r: (-r.version, r.memory_id))


def memory_store_for(data_dir: Path) -> MemoryStore:
    """The store on ``data_dir``/agno.db (the Analyst's shared SqliteDb)."""
    return MemoryStore(agno_db(data_dir))


def memory_store_for_session(db: Session) -> MemoryStore | None:
    """The store next to the app database ``db`` is bound to, or None.

    The app database is ``<data dir>/copilot.db`` (Settings.db_path) and
    Agno's is ``<data dir>/agno.db``, so a caller holding only a session
    (a Reflection tool) still reaches the right memory table.
    """
    database = db.get_bind().url.database
    if not database or database == ":memory:":
        return None
    return memory_store_for(Path(database).parent)


# The memories with their app-side links (scope, proposal).


def _link(db: Session, memory_id: str) -> MemoryLink | None:
    return db.get(MemoryLink, memory_id)


def memory_dict(record: MemoryRecord, link: MemoryLink | None) -> dict[str, Any]:
    scope = scope_mod.stored_scope(link.scope) if link is not None else scope_mod.empty_scope()
    return {
        **record.to_dict(),
        "scope": scope,
        "scope_label": scope_mod.describe(scope),
        "proposal_id": link.proposal_id if link is not None else None,
    }


def list_memories(db: Session, store: MemoryStore) -> list[dict[str, Any]]:
    """Every approved memory with its scope; a memory without a link is global."""
    links = {link.memory_id: link for link in db.scalars(select(MemoryLink))}
    return [memory_dict(record, links.get(record.memory_id)) for record in store.list()]


def get_memory(db: Session, store: MemoryStore, memory_id: str) -> dict[str, Any]:
    record = store.get(memory_id)
    if record is None:
        raise MemoryNotFoundError("memory not found")
    return memory_dict(record, _link(db, memory_id))


def add_memory(
    db: Session,
    store: MemoryStore,
    memory: str,
    topics: Sequence[str] | None = None,
    scope: Mapping[str, Any] | None = None,
    proposal_id: str | None = None,
    *,
    commit: bool = True,
) -> dict[str, Any]:
    """Write an approved memory and its link (committed unless ``commit`` is False).

    The Agno write comes first (it can fail without a transaction we own);
    if the link cannot be stored the memory is removed again, so no memory
    exists without the user's approval trail.
    """
    cleaned_scope = scope_mod.normalise_scope(scope)
    record = store.add(memory, topics)
    try:
        link = MemoryLink(
            memory_id=record.memory_id,
            proposal_id=proposal_id,
            scope=cleaned_scope,
            created_at=utcnow(),
        )
        db.add(link)
        db.flush()
        if commit:
            db.commit()
    except Exception:
        db.rollback()
        store.delete(record.memory_id)
        raise
    return memory_dict(record, link)


def update_memory(
    db: Session,
    store: MemoryStore,
    memory_id: str,
    *,
    memory: str | None = None,
    topics: Sequence[str] | None = None,
    scope: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Edit a memory's text, topics or scope (only the given fields change). Commits."""
    current = store.get(memory_id)
    if current is None:
        raise MemoryNotFoundError("memory not found")
    cleaned_scope = scope_mod.normalise_scope(scope) if scope is not None else None
    if memory is not None or topics is not None:
        current = store.replace(
            memory_id,
            memory if memory is not None else current.memory,
            topics if topics is not None else current.topics,
        )
    link = _link(db, memory_id)
    if cleaned_scope is not None:
        if link is None:
            link = MemoryLink(memory_id=memory_id, scope=cleaned_scope, created_at=utcnow())
            db.add(link)
        else:
            link.scope = cleaned_scope
        db.commit()
    return memory_dict(current, link)


def delete_memory(db: Session, store: MemoryStore, memory_id: str) -> None:
    """Delete a memory from Agno and its link. Commits."""
    store.delete(memory_id)
    link = _link(db, memory_id)
    if link is not None:
        db.delete(link)
        db.commit()
