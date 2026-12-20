"""The proposals queue: validation, dedupe, rejected suppression, approve, edit, reject."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import BestPractice, BestPracticeVersion, MemoryLink, Proposal
from app.services.analysis.prefs import get_analysis_prefs
from app.services.learning import proposals
from app.services.learning.content import EvidenceRuleError, ProposalValidationError
from tests.fixtures.learning_fakes import (
    evidence,
    make_lesson,
    make_lessons,
    make_user,
    memory_store,
    propose_best_practice,
    propose_memory,
)


@pytest.fixture
def user_id(db: Session) -> int:
    return make_user(db)


# Validation and evidence rules.


def test_create_stores_every_part_of_a_proposal(db: Session, user_id: int) -> None:
    ids = make_lessons(db, user_id, 3)
    result = propose_best_practice(db, ids)
    assert result.outcome == "created" and result.status == "created"
    row = result.proposal
    assert row is not None and row.status == "pending"
    assert row.kind == "best_practice" and row.title == "Weekly balance zones"
    assert row.content["rules"][0].startswith("Mark a balance zone")
    assert row.scope == {
        "symbols": [],
        "exchanges": [],
        "timeframes": ["W"],
        "task_tags": ["balance_zone"],
    }
    assert row.evidence["count"] == 3 and row.evidence["important"] is False
    assert {e["lesson_id"] for e in row.evidence["lessons"]} == set(ids)
    assert row.evidence["lessons"][0]["quote"] == "three touches on both edges"
    assert row.confidence == "high"
    assert (row.model_provider, row.model_slug) == ("plan", "plan-alpha")
    assert len(row.fingerprint) == 64


def test_best_practice_needs_three_lessons_or_an_important_one(db: Session, user_id: int) -> None:
    two = make_lessons(db, user_id, 2)
    with pytest.raises(EvidenceRuleError) as info:
        propose_best_practice(db, two)
    assert "at least 3 lessons" in str(info.value) and "memory instead" in str(info.value)
    assert db.scalar(select(Proposal)) is None

    important = make_lesson(db, user_id, "Key rule", important=True)
    result = propose_best_practice(db, [important])
    assert result.outcome == "created"
    assert result.proposal is not None and result.proposal.evidence["important"] is True


def test_importance_comes_from_the_lesson_not_the_model(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    with pytest.raises(EvidenceRuleError):
        proposals.create(
            db,
            "best_practice",
            title="Claimed important",
            content={"rules": ["A rule."]},
            evidence=[{"lesson_id": lesson, "quote": "x", "important": True}],
        )


def test_unknown_lessons_and_bad_content_are_refused(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    with pytest.raises(ProposalValidationError, match="does not exist"):
        propose_memory(db, ["00000000-0000-4000-8000-000000000000"])
    with pytest.raises(ProposalValidationError, match="at least one lesson"):
        proposals.create(db, "memory", title="t", content={"memory": "abc def"}, evidence=[])
    with pytest.raises(ProposalValidationError, match="unknown proposal kind"):
        proposals.create(db, "order", title="t", content={}, evidence=evidence(lesson))
    with pytest.raises(ProposalValidationError, match="unknown analysis preference"):
        proposals.create(
            db,
            "preference",
            title="t",
            content={"changes": {"leverage": 5}},
            evidence=evidence(lesson),
        )
    with pytest.raises(ProposalValidationError, match="pivot_left"):
        proposals.create(
            db,
            "preference",
            title="t",
            content={"changes": {"pivot_left": 500}},
            evidence=evidence(lesson),
        )
    with pytest.raises(ProposalValidationError, match="exchange must be"):
        propose_memory(db, [lesson], scope={"exchange": "NASDAQ"})
    with pytest.raises(ProposalValidationError, match="skill name"):
        proposals.create(
            db,
            "skill_draft",
            title="t",
            content={"name": "Bad Name!", "description": "d", "steps": ["one"]},
            evidence=evidence(lesson),
        )


def test_quotes_are_cleaned_and_capped(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    result = proposals.create(
        db,
        "memory",
        title="t",
        content={"memory": "Prefers weekly charts first"},
        evidence=[{"lesson_id": lesson, "quote": "a\x00b " + "x" * 1000}],
    )
    assert result.proposal is not None
    quote = result.proposal.evidence["lessons"][0]["quote"]
    assert "\x00" not in quote and len(quote) <= 240


# Dedupe and rejected suppression.


def test_same_pending_proposal_merges_evidence(db: Session, user_id: int) -> None:
    first_ids = make_lessons(db, user_id, 3)
    first = propose_best_practice(db, first_ids)
    extra = make_lesson(db, user_id, "Another touch lesson")
    again = propose_best_practice(db, [*first_ids[:2], extra], title="Reworded title")
    assert again.outcome == "merged" and again.status == "duplicate"
    assert first.proposal is not None and again.proposal_id == first.proposal.id
    assert db.scalar(select(Proposal).where(Proposal.id != first.proposal.id)) is None
    db.refresh(first.proposal)
    assert first.proposal.evidence["count"] == 4


def test_rejected_is_suppressed_until_evidence_grows(db: Session, user_id: int) -> None:
    ids = make_lessons(db, user_id, 3)
    first = propose_best_practice(db, ids)
    assert first.proposal is not None
    proposals.reject(db, first.proposal.id, "Only true for NIFTY")

    again = propose_best_practice(db, ids[:3])
    assert again.outcome == "suppressed" and again.proposal is None
    assert "Only true for NIFTY" in (again.reason or "")
    assert again.existing_id == first.proposal.id

    # A best practice needs the evidence rule met by lessons captured since.
    new_lessons = [make_lesson(db, user_id, f"Fresh evidence {i}") for i in range(3)]
    grown = propose_best_practice(db, [*ids, *new_lessons])
    assert grown.outcome == "created" and grown.proposal is not None
    previous = grown.proposal.evidence["previously_rejected"]
    assert previous["proposal_id"] == first.proposal.id
    assert previous["reason"] == "Only true for NIFTY"
    assert previous["new_lesson_ids"] == sorted(new_lessons)


def test_approved_and_in_use_is_a_duplicate(db: Session, user_id: int) -> None:
    ids = make_lessons(db, user_id, 3)
    first = propose_best_practice(db, ids)
    assert first.proposal is not None
    proposals.approve(db, first.proposal.id)
    again = propose_best_practice(db, [*ids, make_lesson(db, user_id)])
    assert again.outcome == "duplicate" and again.existing_id == first.proposal.id


def test_rejected_fingerprints_are_listed(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    result = propose_memory(db, [lesson])
    assert result.proposal is not None
    proposals.reject(db, result.proposal.id, "no")
    (entry,) = proposals.rejected_fingerprints(db)
    assert entry["fingerprint"] == result.proposal.fingerprint
    assert entry["lesson_ids"] == [lesson] and entry["reason"] == "no"


def test_fingerprint_ignores_wording_but_not_scope(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    a = propose_memory(db, [lesson], text="Uses 20/50 EMA on the daily chart.")
    b = propose_memory(db, [lesson], text="uses 20/50 ema on the DAILY chart")
    c = propose_memory(
        db, [lesson], text="Uses 20/50 EMA on the daily chart", scope={"symbol": "TCS"}
    )
    assert a.outcome == "created" and b.outcome == "merged" and c.outcome == "created"


# Decisions.


def test_approve_memory_writes_agno_and_link(db: Session, user_id: int, tmp_path: Path) -> None:
    store = memory_store(tmp_path)
    lesson = make_lesson(db, user_id)
    result = propose_memory(db, [lesson], scope={"timeframe": "D"})
    assert result.proposal is not None
    with pytest.raises(proposals.ProposalStateError, match="memory store"):
        proposals.approve(db, result.proposal.id)
    row = proposals.approve(db, result.proposal.id, memory_store=store)
    assert row.status == "approved" and row.decided_at is not None
    memory_id = row.result_ref["memory_id"]
    (record,) = store.list()
    assert record.memory_id == memory_id and record.memory == "Uses 20/50 EMA on the daily chart"
    link = db.get(MemoryLink, memory_id)
    assert link is not None and link.proposal_id == row.id and link.scope["timeframes"] == ["D"]


def test_approve_best_practice_creates_v1(db: Session, user_id: int) -> None:
    ids = make_lessons(db, user_id, 3)
    result = propose_best_practice(db, ids)
    assert result.proposal is not None
    row = proposals.approve(db, result.proposal.id)
    practice = db.get(BestPractice, row.result_ref["best_practice_id"])
    assert practice is not None and practice.enabled and practice.current_version == 1
    version = db.scalar(select(BestPracticeVersion))
    assert version is not None and version.created_from_proposal_id == row.id
    assert version.evidence["count"] == 3


def test_approve_preference_patches_prefs_and_keeps_previous(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    result = proposals.create(
        db,
        "preference",
        title="Stronger pivots",
        content={"changes": {"pivot_strength": 5}},
        evidence=evidence(lesson),
    )
    assert result.proposal is not None
    assert result.proposal.content == {"changes": {"pivot_left": 5, "pivot_right": 5}}
    row = proposals.approve(db, result.proposal.id)
    prefs = get_analysis_prefs(db)
    assert (prefs.pivot_left, prefs.pivot_right) == (5, 5)
    assert row.result_ref["previous"] == {"pivot_left": 3, "pivot_right": 3}
    outcome = proposals.undo_preference(db, row.id)
    assert outcome["restored"] == {"pivot_left": 3, "pivot_right": 3}
    assert get_analysis_prefs(db).pivot_left == 3
    with pytest.raises(proposals.ProposalStateError, match="already undone"):
        proposals.undo_preference(db, row.id)


def test_skill_draft_is_kept_never_activated(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    result = proposals.create(
        db,
        "skill_draft",
        title="Weekly balance procedure",
        content={
            "name": "weekly-balance-zones",
            "description": "Find weekly balance zones the way the user does.",
            "steps": ["Load W bars", "Detect balance zones with 3 touches", "Draw the best one"],
            "parameters": {"balance_min_touches": 3},
            "tools": ["detect_balance_zones", "draw_annotations"],
        },
        evidence=evidence(lesson),
    )
    assert result.proposal is not None
    assert proposals.to_dict(result.proposal)["activatable"] is False
    row = proposals.approve(db, result.proposal.id)
    assert row.status == "approved"
    assert row.result_ref["activated"] is False and row.result_ref["kept"] is True


def test_edit_then_approve_records_original_and_distance(
    db: Session, user_id: int, tmp_path: Path
) -> None:
    store = memory_store(tmp_path)
    lesson = make_lesson(db, user_id)
    result = propose_memory(db, [lesson])
    assert result.proposal is not None
    row = proposals.edit_and_approve(
        db,
        result.proposal.id,
        content={"memory": "Uses 20/50 EMA on daily, 10/20 on weekly"},
        scope={"timeframes": ["D", "W"]},
        memory_store=store,
    )
    assert row.status == "edited"
    assert row.original_content["content"]["memory"] == "Uses 20/50 EMA on the daily chart"
    assert row.content["memory"] == "Uses 20/50 EMA on daily, 10/20 on weekly"
    assert row.scope["timeframes"] == ["D", "W"]
    assert 0 < row.edit_distance < 1
    assert store.get(row.result_ref["memory_id"]).memory.endswith("10/20 on weekly")


def test_edit_is_validated_like_a_new_proposal(db: Session, user_id: int) -> None:
    ids = make_lessons(db, user_id, 3)
    result = propose_best_practice(db, ids)
    assert result.proposal is not None
    with pytest.raises(ProposalValidationError, match="at least one concrete rule"):
        proposals.edit_and_approve(db, result.proposal.id, content={"rules": []})
    db.refresh(result.proposal)
    assert result.proposal.status == "pending"


def test_reject_records_reason_and_blocks_second_decision(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    result = propose_memory(db, [lesson])
    assert result.proposal is not None
    row = proposals.reject(db, result.proposal.id, "  I do not use EMAs  ")
    assert row.status == "rejected" and row.decision_reason == "I do not use EMAs"
    with pytest.raises(proposals.ProposalStateError, match="already rejected"):
        proposals.approve(db, row.id)
    with pytest.raises(proposals.ProposalNotFoundError):
        proposals.reject(db, "missing")


def test_list_and_dict_shape(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    propose_memory(db, [lesson])
    (row,) = proposals.list_proposals(db, status="pending")
    data = proposals.to_dict(row)
    for key in (
        "kind",
        "title",
        "content",
        "scope",
        "evidence",
        "rationale",
        "confidence",
        "model",
        "status",
        "fingerprint",
    ):
        assert key in data
    assert data["scope_label"] == "global"
    assert proposals.list_proposals(db, status="approved") == []
    with pytest.raises(ProposalValidationError):
        proposals.list_proposals(db, status="weird")
