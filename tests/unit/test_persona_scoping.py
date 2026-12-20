"""Persona scope: retrieval and skill selection apply scoped knowledge only to its persona."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.db.models import BestPractice, MemoryLink, Skill
from app.services.learning import best_practices, retrieval
from app.services.learning import memory_store as memory_mod
from app.services.learning.memory_store import MemoryStore
from app.services.personas import crud, scoping
from app.services.personas.model import PersonaIn
from app.services.skills import apply
from tests.fixtures.learning_fakes import make_user, memory_store
from tests.fixtures.skill_core_fakes import approved_skill


@pytest.fixture
def store(tmp_path: Path) -> MemoryStore:
    return memory_store(tmp_path)


def _practice(db: Session, title: str, persona_scope: str | None = None) -> str:
    row = best_practices.create(
        db,
        title=title,
        body=f"{title} body",
        rules=[f"{title} rule."],
        scope={},
        evidence={"lessons": [], "count": 0, "important": False},
    )
    row.persona_scope = persona_scope
    db.commit()
    return row.id


def _select(db: Session, store: MemoryStore | None, persona_id: str | None) -> Any:
    return retrieval.select_applicable(
        db, "RELIANCE", "NSE", ["D"], [], 2000, memory_store=store, persona_id=persona_id
    )


def _personas(db: Session) -> tuple[str, str]:
    swing = crud.create_persona(db, PersonaIn.model_validate({"name": "Swing"}))
    intraday = crud.create_persona(db, PersonaIn.model_validate({"name": "Intraday"}))
    return swing.id, intraday.id


def test_best_practices_follow_the_persona_scope(db: Session) -> None:
    swing, intraday = _personas(db)
    shared = _practice(db, "Shared rule")
    only_swing = _practice(db, "Swing rule", swing)
    only_intraday = _practice(db, "Intraday rule", intraday)

    def ids(persona_id: str | None) -> set[str]:
        return {b["id"] for b in _select(db, None, persona_id).best_practices}

    assert ids(swing) == {shared, only_swing}
    assert ids(intraday) == {shared, only_intraday}
    # Without a persona only shared knowledge applies.
    assert ids(None) == {shared}
    assert retrieval.persona_matches(None, None)
    assert not retrieval.persona_matches(swing, None)


def test_memories_follow_the_persona_scope(db: Session, store: MemoryStore) -> None:
    swing, intraday = _personas(db)
    memory_mod.add_memory(db, store, "Shared habit of the user", [], None)
    scoped = memory_mod.add_memory(db, store, "Swing only habit", [], None)
    memory_id = scoped["memory_id"] if isinstance(scoped, dict) and "memory_id" in scoped else None
    if memory_id is None:
        memory_id = next(r.memory_id for r in store.list() if r.memory == "Swing only habit")
    scoping.set_scope(db, "memory", memory_id, swing, memory_store=store)

    swing_texts = [m["text"] for m in _select(db, store, swing).memories]
    intraday_texts = [m["text"] for m in _select(db, store, intraday).memories]
    assert sorted(swing_texts) == ["Shared habit of the user", "Swing only habit"]
    assert intraday_texts == ["Shared habit of the user"]


def test_skills_follow_the_persona_scope(db: Session) -> None:
    swing, intraday = _personas(db)
    user = make_user(db)
    row = approved_skill(db, user)
    scoping.set_scope(db, "skill", row.skill_id, swing)

    def listed(persona_id: str | None) -> list[str]:
        selection = apply.select_applicable_skills(
            db, "RELIANCE", "NSE", ["D", "W"], ["analysis"], persona=persona_id
        )
        return [item["id"] for item in selection.items]

    assert listed(swing) == [row.skill_id]
    assert listed(intraday) == []
    assert listed(None) == []
    scoping.set_scope(db, "skill", row.skill_id, None)
    assert listed(intraday) == [row.skill_id]


def test_set_scope_validates_kind_item_and_persona(db: Session, store: MemoryStore) -> None:
    swing, _ = _personas(db)
    practice = _practice(db, "Rule")
    done = scoping.set_scope(db, "best_practice", practice, swing)
    assert done == {"kind": "best_practice", "id": practice, "title": "Rule", "persona_id": swing}
    assert db.get(BestPractice, practice).persona_scope == swing
    with pytest.raises(crud.PersonaError):
        scoping.set_scope(db, "order", practice, swing)
    with pytest.raises(crud.PersonaError) as missing:
        scoping.set_scope(db, "best_practice", "nope", swing)
    assert missing.value.status == 404
    with pytest.raises(crud.PersonaError):
        scoping.set_scope(db, "best_practice", practice, "no-such-persona")
    with pytest.raises(crud.PersonaError):
        scoping.set_scope(db, "skill", "nope", swing)
    # A memory unknown to the store cannot be scoped; a known one without a link gets one.
    with pytest.raises(crud.PersonaError):
        scoping.set_scope(db, "memory", "nope", swing, memory_store=store)
    record = store.add("Unlinked memory", [])
    scoping.set_scope(db, "memory", record.memory_id, swing, memory_store=store)
    assert db.get(MemoryLink, record.memory_id).persona_scope == swing


def test_items_list_every_kind_with_its_scope(db: Session, store: MemoryStore) -> None:
    swing, _ = _personas(db)
    user = make_user(db)
    _practice(db, "Listed rule", swing)
    skill = approved_skill(db, user)
    memory_mod.add_memory(db, store, "Listed memory", [], None)
    rows = scoping.items(db, memory_store=store)
    kinds = {(r["kind"], r["title"], r["scope"]) for r in rows}
    assert ("best_practice", "Listed rule", swing) in kinds
    assert ("memory", "Listed memory", None) in kinds
    assert any(r["kind"] == "skill" and r["id"] == skill.skill_id for r in rows)
    assert db.get(Skill, skill.skill_id).persona_scope is None


def test_a_skill_scoped_to_the_chat_persona_reaches_agno_and_can_be_followed(
    db: Session,
) -> None:
    """The runner loads the same persona's skills that the context listed (review fix)."""
    import json
    from types import SimpleNamespace

    from app.agents import runner

    swing, intraday = _personas(db)
    user = make_user(db)
    row = approved_skill(db, user)
    scoping.set_scope(db, "skill", row.skill_id, swing)

    def turn(persona_id: str | None) -> tuple[Any, Any]:
        selection = apply.select_applicable_skills(
            db, "RELIANCE", "NSE", ["D", "W"], ["analysis"], persona=persona_id
        )
        env = SimpleNamespace(skills=None, attachment_service=None)
        skills, _, _ = runner._turn_skills(
            db,
            SimpleNamespace(user_id=user),  # type: ignore[arg-type]
            SimpleNamespace(skills=selection),  # type: ignore[arg-type]
            env,  # type: ignore[arg-type]
            False,
            0,
            persona_id=persona_id,
        )
        return skills, env

    skills, env = turn(swing)
    assert skills is not None
    assert [item.skill_id for item in skills.loaded] == [row.skill_id]
    answer = json.loads(skills._instructions_tool(skills.loaded[0].name))
    assert answer["ok"] is True
    assert env.skills.applied({"skills": []})["skills"], "following must apply the skill"
    # Another persona (and no persona) neither lists nor loads it.
    assert turn(intraday)[0] is None
    assert turn(None)[0] is None
