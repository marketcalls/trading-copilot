"""A persona-scoped skill shows the persona's name, not its id, on the Skills pages."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.api.skills_views import library
from app.db.models.persona import DEFAULT_PERSONA_ID
from app.services.personas import crud
from app.services.skills import service
from tests.fixtures.skill_core_fakes import spec


def test_scoped_skill_carries_the_persona_name(db: Session) -> None:
    crud.default_persona(db)
    db.commit()
    row = service.create_draft(db, spec(), user_id=None, persona_scope=DEFAULT_PERSONA_ID)
    skill = service.get_skill(db, row.skill_id)
    data = service.to_dict(db, skill)
    assert data["persona_scope_name"] == "Analyst (default)"
    (item,) = library(db, {})["skills"]
    assert item["persona_scope_name"] == "Analyst (default)"


def test_unscoped_or_deleted_persona_has_no_name(db: Session) -> None:
    row = service.create_draft(db, spec(), user_id=None, persona_scope="gone-persona")
    data = service.to_dict(db, service.get_skill(db, row.skill_id))
    assert data["persona_scope_name"] is None
    (item,) = library(db, {})["skills"]
    assert item["persona_scope_name"] is None
