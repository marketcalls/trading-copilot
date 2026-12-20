"""The skill version lifecycle: drafts, versions, test-gated approval, rollback, on/off, diff."""

from __future__ import annotations

from pathlib import Path

import pytest
from agno.skills.validator import validate_skill_directory
from sqlalchemy.orm import Session

from app.db.models import Proposal, Skill, SkillExample, SkillVersion
from app.services.learning import proposals
from app.services.skills import service
from app.services.skills.model import SkillSpecError
from app.services.skills.service import SkillNotFoundError, SkillStateError
from tests.fixtures.learning_fakes import evidence, make_lesson, make_user
from tests.fixtures.skill_core_fakes import approved_skill, finish_run, spec


@pytest.fixture
def user(db: Session) -> int:
    return make_user(db)


def test_a_draft_is_inactive_until_approved(db: Session, user: int) -> None:
    row = service.create_draft(db, spec(), user_id=user)
    skill = db.get(Skill, row.skill_id)
    assert (row.version, row.status, row.source) == (1, "draft", "agent")
    assert skill.current_version is None and skill.enabled is True
    data = service.get(db, skill.id)
    assert data["active"] is False
    assert data["pending_versions"] == [1]
    assert "## Steps" in row.body_markdown and "balance_min_touches: 3" in row.body_markdown


def test_names_are_unique(db: Session, user: int) -> None:
    service.create_draft(db, spec(), user_id=user)
    with pytest.raises(SkillStateError, match="already exists"):
        service.create_draft(db, spec(title="Other"), user_id=user)


def test_approve_requires_a_finished_test_run(db: Session, user: int) -> None:
    row = service.create_draft(db, spec(), user_id=user)
    with pytest.raises(SkillStateError, match="test"):
        service.approve(db, row.skill_id, 1)
    finish_run(db, row, status="running")
    with pytest.raises(SkillStateError, match="test"):
        service.approve(db, row.skill_id, 1)
    finish_run(db, row, pass_rate=0.25)
    approved = service.approve(db, row.skill_id, 1, reason="looks right")
    # A low pass rate does not block approval, but it is reported.
    assert approved["status"] == "approved"
    assert approved["latest_test"]["pass_rate"] == 0.25
    assert approved["latest_test"]["low_pass_rate"] is True
    skill = db.get(Skill, row.skill_id)
    assert skill.current_version == 1
    assert service.get(db, skill.id)["active"] is True


def test_new_versions_supersede_on_approval(db: Session, user: int) -> None:
    v1 = approved_skill(db, user)
    v2 = service.new_version(
        db,
        v1.skill_id,
        spec(name=None, tool_params={"balance_min_touches": 4}),
        user_id=user,
        change_summary="Four touches",
    )
    assert (v2.version, v2.status, v2.change_summary) == (2, "draft", "Four touches")
    # The approved v1 stays live while v2 is a draft.
    assert db.get(Skill, v1.skill_id).current_version == 1
    finish_run(db, v2)
    service.approve(db, v1.skill_id, 2)
    db.refresh(v1)
    assert v1.status == "superseded"
    assert db.get(Skill, v1.skill_id).current_version == 2


def test_a_new_version_cannot_rename(db: Session, user: int) -> None:
    v1 = service.create_draft(db, spec(), user_id=user)
    with pytest.raises(SkillSpecError, match="rename"):
        service.new_version(db, v1.skill_id, spec(name="another-name"), user_id=user)


def test_reject_keeps_the_reason_and_blocks_approval(db: Session, user: int) -> None:
    row = service.create_draft(db, spec(), user_id=user)
    finish_run(db, row)
    rejected = service.reject(db, row.skill_id, 1, "too loose")
    assert rejected["status"] == "rejected" and rejected["decision_reason"] == "too loose"
    with pytest.raises(SkillStateError):
        service.approve(db, row.skill_id, 1)
    with pytest.raises(SkillStateError):
        service.reject(db, row.skill_id, 1, "again")


def test_rollback_makes_an_earlier_approved_version_current(db: Session, user: int) -> None:
    v1 = approved_skill(db, user)
    v2 = service.new_version(db, v1.skill_id, spec(title="Weekly zones v2"), user_id=user)
    finish_run(db, v2)
    service.approve(db, v1.skill_id, 2)
    result = service.rollback(db, v1.skill_id, 1)
    assert result["current_version"] == 1
    assert result["title"] == "Weekly balance zones"
    db.refresh(v1)
    db.refresh(v2)
    assert (v1.status, v2.status) == ("approved", "superseded")
    # And forward again to v2.
    assert service.rollback(db, v1.skill_id, 2)["current_version"] == 2


def test_rollback_refuses_versions_that_were_never_approved(db: Session, user: int) -> None:
    v1 = approved_skill(db, user)
    service.new_version(db, v1.skill_id, spec(), user_id=user)
    with pytest.raises(SkillStateError, match="never approved"):
        service.rollback(db, v1.skill_id, 2)
    with pytest.raises(SkillStateError, match="already"):
        service.rollback(db, v1.skill_id, 1)
    with pytest.raises(SkillNotFoundError):
        service.rollback(db, v1.skill_id, 9)


def test_enable_and_disable(db: Session, user: int) -> None:
    v1 = approved_skill(db, user)
    assert service.set_enabled(db, v1.skill_id, False)["active"] is False
    assert service.set_enabled(db, v1.skill_id, True)["active"] is True
    with pytest.raises(SkillNotFoundError):
        service.set_enabled(db, "missing", True)


def test_diff_between_versions(db: Session, user: int) -> None:
    v1 = approved_skill(db, user)
    service.new_version(
        db,
        v1.skill_id,
        spec(
            tool_params={"balance_min_touches": 4, "balance_max_zones": 3},
            steps=["Call detect_balance_zones on the weekly timeframe.", "Keep four-touch zones."],
        ),
        user_id=user,
    )
    result = service.diff(db, v1.skill_id, 1, 2)
    assert result["changed"] is True
    assert result["tool_params"] == {
        "added": {"balance_max_zones": 3},
        "removed": {"balance_min_bars": 6},
        "changed": {"balance_min_touches": {"before": 3, "after": 4}},
    }
    assert "steps" in result["fields"] and "title" not in result["fields"]
    assert any(line.startswith("+") and "four-touch" in line for line in result["unified"])
    same = service.diff(db, v1.skill_id, 1, 1)
    assert same["changed"] is False and same["unified"] == []


def test_examples_must_be_the_users_own(db: Session, user: int) -> None:
    other = make_user(db, "someone-else")
    mine = make_lesson(db, user)
    theirs = make_lesson(db, other)
    row = service.create_draft(
        db, spec(examples=[{"kind": "lesson", "ref_id": mine, "caption": "mine"}]), user_id=user
    )
    assert [e.ref_id for e in db.query(SkillExample).filter_by(skill_version_id=row.id)] == [mine]
    with pytest.raises(SkillSpecError, match="does not exist"):
        service.new_version(
            db, row.skill_id, spec(examples=[{"kind": "lesson", "ref_id": theirs}]), user_id=user
        )
    with pytest.raises(SkillSpecError, match="chart snapshot"):
        service.new_version(
            db,
            row.skill_id,
            spec(examples=[{"kind": "chart_snapshot", "ref_id": mine}]),
            user_id=user,
        )


def test_approval_exports_a_valid_agno_bundle(db: Session, user: int, tmp_path: Path) -> None:
    row = service.create_draft(db, spec(), user_id=user)
    finish_run(db, row)
    service.approve(db, row.skill_id, 1, data_dir=tmp_path)
    folder = tmp_path / "skills" / "weekly-balance-zones"
    assert (folder / "SKILL.md").is_file()
    assert validate_skill_directory(folder) == []
    assert not (folder / "scripts").exists()


def test_a_skill_draft_proposal_becomes_a_skill_draft(db: Session, user: int) -> None:
    lesson = make_lesson(db, user)
    created = proposals.create(
        db,
        "skill_draft",
        title="Weekly zones",
        content={
            "name": "weekly-zones",
            "description": "Weekly balance zones with three touches.",
            "steps": ["Find the weekly balance zone.", "Check three touches."],
            "parameters": {"balance_touches": 3},
            "tools": ["detect_balance_zones"],
        },
        scope={"timeframes": ["W"], "task_tags": ["balance_zone"]},
        evidence=evidence(lesson),
    )
    proposal_id = created.proposal.id
    row = service.from_proposal(db, proposal_id, user_id=user)
    assert (row.version, row.status, row.source_proposal_id) == (1, "draft", proposal_id)
    assert row.tool_params == {"balance_min_touches": 3}
    assert row.triggers["timeframes"] == ["W"]
    examples = db.query(SkillExample).filter_by(skill_version_id=row.id).all()
    assert [(e.kind, e.ref_id) for e in examples] == [("lesson", lesson)]
    proposal = db.get(Proposal, proposal_id)
    assert proposal.status == "approved"
    assert proposal.result_ref["skill_id"] == row.skill_id
    with pytest.raises(SkillStateError, match="already"):
        service.from_proposal(db, proposal_id, user_id=user)


def test_only_skill_draft_proposals_convert(db: Session, user: int) -> None:
    lesson = make_lesson(db, user)
    created = proposals.create(
        db,
        "memory",
        title="EMA",
        content={"memory": "uses 20 EMA", "topics": []},
        evidence=evidence(lesson),
    )
    with pytest.raises(SkillStateError, match="skill draft"):
        service.from_proposal(db, created.proposal.id, user_id=user)
    with pytest.raises(SkillNotFoundError):
        service.from_proposal(db, "missing", user_id=user)


def test_list_and_versions(db: Session, user: int) -> None:
    v1 = approved_skill(db, user)
    service.new_version(db, v1.skill_id, spec(), user_id=user)
    listed = service.list_skills(db)
    assert [s["name"] for s in listed] == ["weekly-balance-zones"]
    detail = service.get(db, v1.skill_id)
    assert [v["version"] for v in detail["versions"]] == [1, 2]
    assert detail["versions"][0]["test_runs"][0]["status"] == "finished"
    assert db.query(SkillVersion).count() == 2


# Review fixes: builder-made drafts link their proposal; a run's replaced drafts close.


def _builder_run(db: Session, run_id: str = "run-1") -> str:
    from app.db.base import utcnow
    from app.db.models import SkillBuilderRun

    db.add(SkillBuilderRun(id=run_id, trigger="button", status="running", started_at=utcnow()))
    db.commit()
    return run_id


def _skill_draft_proposal(db: Session, user: int) -> str:
    lesson = make_lesson(db, user)
    created = proposals.create(
        db,
        "skill_draft",
        title="Weekly zones",
        content={"name": "weekly-zones", "description": "Weekly zones.", "steps": ["Find."]},
        scope={"timeframes": ["W"]},
        evidence=evidence(lesson),
    )
    return created.proposal.id


def test_a_builder_draft_from_a_proposal_marks_it_used(db: Session, user: int) -> None:
    from app.agents.tools.skill_builder_tools import ServicesBackend

    proposal_id = _skill_draft_proposal(db, user)
    result = ServicesBackend().create_draft(
        db, spec(), user_id=user, builder_run_id=_builder_run(db), source_proposal_id=proposal_id
    )
    proposal = db.get(Proposal, proposal_id)
    db.refresh(proposal)
    assert proposal.status == "approved"
    assert proposal.result_ref == {
        "kept": True,
        "activated": False,
        "skill_id": result["skill_id"],
        "version": 1,
    }
    # Neither the Learning page's button nor the next builder run can reuse it.
    with pytest.raises(SkillStateError, match="already"):
        service.from_proposal(db, proposal_id, user_id=user)
    assert ServicesBackend().skill_drafts(db) == []


def test_a_builder_edit_from_a_proposal_marks_it_used(db: Session, user: int) -> None:
    from app.agents.tools.skill_builder_tools import ServicesBackend

    first = service.create_draft(db, spec(), user_id=user)
    proposal_id = _skill_draft_proposal(db, user)
    result = ServicesBackend().new_version(
        db,
        first.skill_id,
        spec(title="Weekly zones v2"),
        user_id=user,
        source_proposal_id=proposal_id,
        change_summary="From the proposal",
    )
    assert result["version"] == 2
    proposal = db.get(Proposal, proposal_id)
    db.refresh(proposal)
    assert proposal.status == "approved" and proposal.result_ref["version"] == 2


def test_a_builder_run_closes_the_drafts_it_replaced(db: Session, user: int) -> None:
    _builder_run(db)
    v1 = service.create_draft(db, spec(), user_id=user, builder_run_id="run-1")
    other = service.new_version(db, v1.skill_id, spec(title="By hand"), user_id=user)
    v3 = service.new_version(
        db, v1.skill_id, spec(title="Tuned"), user_id=user, builder_run_id="run-1"
    )
    db.refresh(v1)
    db.refresh(other)
    assert v1.status == "rejected"
    assert v1.decision_reason == f"replaced by v{v3.version} in the same builder run"
    # Versions from elsewhere stay open for review.
    assert other.status == "draft" and v3.status == "draft"
    finish_run(db, v1)
    with pytest.raises(SkillStateError):
        service.approve(db, v1.skill_id, 1)
