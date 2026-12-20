"""The DB-backed Agno loader: only approved current versions, no scripts, no script tool."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from agno.agent import Agent
from agno.skills import LocalSkills, Skills
from sqlalchemy.orm import Session

from app.agents import analyst
from app.db.models import Skill, SkillVersion
from app.services.skills import loader, service
from app.services.skills import markdown as md
from app.services.skills.loader import (
    ANALYST_SKILL_TOOLS,
    DbSkillLoader,
    SafeSkills,
    UnsafeSkillToolError,
    build_turn_skills,
    check_skill_tool_names,
)
from app.services.skills.model import parse_spec
from tests.fixtures.learning_fakes import make_lesson, make_user
from tests.fixtures.skill_core_fakes import approved_skill, finish_run, spec


@pytest.fixture
def user(db: Session) -> int:
    return make_user(db)


def test_only_enabled_approved_current_versions_load(db: Session, user: int) -> None:
    live = approved_skill(db, user)
    service.create_draft(db, spec(name="draft-only", title="Draft only"), user_id=user)
    disabled = approved_skill(db, user, name="switched-off", title="Switched off")
    service.set_enabled(db, disabled.skill_id, False)
    rejected = service.create_draft(db, spec(name="rejected-one", title="Rejected"), user_id=user)
    finish_run(db, rejected)
    service.reject(db, rejected.skill_id, 1, "no")
    # A newer draft of the live skill does not replace the approved version.
    service.new_version(db, live.skill_id, spec(title="Unapproved v2"), user_id=user)

    items = loader.load_approved(db)
    assert [(i.name, i.version, i.title) for i in items] == [
        ("weekly-balance-zones", 1, "Weekly balance zones")
    ]


def test_persona_scoped_skills_load_only_for_that_persona(db: Session, user: int) -> None:
    row = approved_skill(db, user)
    skill = db.get(Skill, row.skill_id)
    skill.persona_scope = "swing-trader"
    db.commit()
    assert loader.load_approved(db) == []
    assert [i.name for i in loader.load_approved(db, persona="swing-trader")] == [skill.name]


def test_agno_skills_have_no_scripts_and_no_disk_path(db: Session, user: int) -> None:
    lesson = make_lesson(db, user, "Three touches")
    approved_skill(db, user, examples=[{"kind": "lesson", "ref_id": lesson}])
    (skill,) = DbSkillLoader.from_db(db).load()
    assert skill.scripts == []
    assert skill.source_path.startswith("db://skills/weekly-balance-zones/")
    assert not Path(skill.source_path).exists()
    assert skill.references == ["examples.md"]
    assert skill.metadata["version"] == 1


def test_get_skill_script_is_absent_and_refuses(db: Session, user: int) -> None:
    approved_skill(db, user)
    skills = build_turn_skills(db)
    assert isinstance(skills, SafeSkills)
    names = {tool.name for tool in skills.get_tools()}
    assert names == ANALYST_SKILL_TOOLS
    assert "get_skill_script" not in names
    refused = json.loads(skills._get_skill_script("weekly-balance-zones", "x.py", execute=True))
    assert refused["ok"] is False
    snippet = skills.get_system_prompt_snippet()
    assert "get_skill_script" not in snippet and "no scripts" in snippet


def test_the_agent_gets_only_the_safe_skill_tools(db: Session, user: int) -> None:
    approved_skill(db, user)
    skills = build_turn_skills(db)
    agent = analyst.build_agent(
        model=None, tools=[], context_text="", session_id="s", db=None, skills=skills
    )
    assert isinstance(agent, Agent)
    tool_names = {tool.name for tool in agent.skills.get_tools()}
    assert "get_skill_script" not in tool_names


def test_the_analyst_refuses_plain_agno_skills(tmp_path: Path) -> None:
    parsed = parse_spec(spec())
    folder = md.write_to_disk(tmp_path, parsed.name, md.bundle_files(parsed, 1))
    (folder / "scripts").mkdir()
    (folder / "scripts" / "run.py").write_text("print('x')", encoding="utf-8")
    plain = Skills(loaders=[LocalSkills(str(folder))])
    assert "get_skill_script" in {tool.name for tool in plain.get_tools()}
    with pytest.raises(TypeError):
        analyst.build_agent(
            model=None, tools=[], context_text="", session_id="s", db=None, skills=plain
        )


def test_skill_tool_names_are_checked() -> None:
    assert check_skill_tool_names(["get_skill_instructions"]) == ["get_skill_instructions"]
    for bad in (["get_skill_script"], ["place_order"], ["get_skill_reference"] * 2):
        with pytest.raises(UnsafeSkillToolError):
            check_skill_tool_names(bad)


def test_instructions_tool_follows_and_returns_params(db: Session, user: int) -> None:
    approved_skill(db, user)
    followed: list[str] = []
    skills = build_turn_skills(db, on_follow=lambda item: followed.append(item.label))
    assert skills is not None
    answer = json.loads(skills._instructions_tool("weekly-balance-zones"))
    assert answer["ok"] is True
    assert answer["cite_as"] == "Skill 'Weekly balance zones' v1"
    assert answer["tool_params"] == {"balance_min_bars": 6, "balance_min_touches": 3}
    assert "## Steps" in answer["instructions"]
    assert followed == ["Skill 'Weekly balance zones' v1"]
    missing = json.loads(skills._instructions_tool("nope"))
    assert missing["ok"] is False and missing["available_skills"] == ["weekly-balance-zones"]


def test_references_come_from_memory_not_disk(db: Session, user: int) -> None:
    lesson = make_lesson(db, user, "Three touches")
    approved_skill(db, user, examples=[{"kind": "lesson", "ref_id": lesson}])
    skills = build_turn_skills(db)
    assert skills is not None
    answer = json.loads(skills._reference_tool("weekly-balance-zones", "examples.md"))
    assert answer["ok"] is True and "Three touches" in answer["content"]
    traversal = json.loads(skills._reference_tool("weekly-balance-zones", "../../SKILL.md"))
    assert traversal["ok"] is False


def test_a_row_that_no_longer_validates_is_skipped(db: Session, user: int) -> None:
    row = approved_skill(db, user)
    version = db.get(SkillVersion, row.id)
    version.tool_params = {"balance_min_touches": 0}
    db.commit()
    assert loader.load_approved(db) == []
    assert build_turn_skills(db) is None
