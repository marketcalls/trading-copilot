"""The approval gate of the proposals queue: what a click consents to, and what comes back.

Each test guards one review finding of Phase 7: a preference proposal is
global in storage and on the card; a rejected proposal stays suppressed
against rewording, rescoping and unrelated old lessons; a decision made in
another session while a run streams is never overwritten; the text the
user approved after editing dedupes; an empty edit is an approval; a skill
draft cannot be edited.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import Lesson, Proposal
from app.services.learning import memory_store as memory_mod
from app.services.learning import proposals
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


def _backdate(db: Session, lesson_id: str, days: int = 30) -> None:
    """Make a lesson look captured long before any decision in the test."""
    row = db.get(Lesson, lesson_id)
    assert row is not None
    row.created_at = row.created_at - timedelta(days=days)
    row.updated_at = row.created_at
    db.commit()


def _preference(
    db: Session, lesson_ids: list[str], changes: dict[str, Any], scope: Any = None
) -> proposals.CreateResult:
    return proposals.create(
        db,
        "preference",
        title="Balance zones need more touches",
        content={"changes": changes},
        scope=scope,
        evidence=evidence(*lesson_ids),
        rationale="Seen in lessons.",
    )


# Finding 1 and 21: a preference proposal is global, in storage and in the fingerprint.


def test_preference_scope_is_stored_global_and_kept_as_context(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    result = _preference(
        db, [lesson], {"balance_min_touches": 4}, {"symbols": ["BANKNIFTY"], "timeframes": ["W"]}
    )
    row = result.proposal
    assert row is not None
    assert row.scope == {"symbols": [], "exchanges": [], "timeframes": [], "task_tags": []}
    assert row.evidence["observed_on"]["symbols"] == ["BANKNIFTY"]
    assert row.evidence["observed_on"]["timeframes"] == ["W"]
    assert proposals.to_dict(row)["scope_label"] == "global"


def test_edit_cannot_narrow_a_preference(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    result = _preference(db, [lesson], {"balance_min_touches": 4})
    assert result.proposal is not None
    row = proposals.edit_and_approve(
        db,
        result.proposal.id,
        content={"changes": {"balance_min_touches": 5}},
        scope={"timeframes": ["W"]},
    )
    assert row.status == "edited" and row.scope["timeframes"] == []


# Findings 3, 12, 20: rewording or rescoping a rejected proposal does not bring it back.


def test_rejected_preference_is_suppressed_under_another_scope(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    first = _preference(db, [lesson], {"balance_min_touches": 3}, {"timeframes": ["W"]})
    assert first.proposal is not None
    proposals.reject(db, first.proposal.id, "Two touches are enough for me")
    again = _preference(db, [lesson], {"balance_min_touches": 3}, {"symbols": ["RELIANCE"]})
    assert again.outcome == "suppressed"
    assert "Two touches are enough for me" in (again.reason or "")


def test_rejected_preference_field_is_suppressed_with_another_value(
    db: Session, user_id: int
) -> None:
    lesson = make_lesson(db, user_id)
    first = _preference(db, [lesson], {"balance_min_touches": 3})
    assert first.proposal is not None
    proposals.reject(db, first.proposal.id, "No")
    again = _preference(db, [lesson], {"balance_min_touches": 4})
    assert again.outcome == "suppressed" and again.existing_id == first.proposal.id
    assert "very similar" in (again.reason or "")


def test_reworded_rejected_memory_is_suppressed(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    first = propose_memory(db, [lesson], text="uses 20/50 EMA on daily")
    assert first.proposal is not None
    proposals.reject(db, first.proposal.id, "I use the 9/21 EMA")
    again = propose_memory(db, [lesson], text="uses the 20/50 EMA on daily")
    assert again.outcome == "suppressed"
    assert "I use the 9/21 EMA" in (again.reason or "")
    # Different numbers are a different memory, not a rewording.
    other = propose_memory(db, [lesson], text="uses 9/21 EMA on daily")
    assert other.outcome == "created"


def test_best_practice_with_mostly_the_same_rules_is_suppressed(db: Session, user_id: int) -> None:
    ids = make_lessons(db, user_id, 3)
    first = propose_best_practice(
        db, ids, rules=["Mark a zone after 3 touches.", "Use the weekly."]
    )
    assert first.proposal is not None
    proposals.reject(db, first.proposal.id, "Too strict")
    again = propose_best_practice(
        db, ids, rules=["Mark a zone after 3 touches.", "Use the weekly.", "Wait for a close."]
    )
    assert again.outcome == "suppressed"


# Findings 2, 12, 13: only quoted lessons captured after the decision count as new.


def test_unrelated_old_lesson_does_not_lift_a_rejection(db: Session, user_id: int) -> None:
    lesson_a = make_lesson(db, user_id)
    lesson_b = make_lesson(db, user_id, "Trendline lesson from last month")
    _backdate(db, lesson_b)
    first = propose_memory(db, [lesson_a], text="uses 20/50 EMA on daily")
    assert first.proposal is not None
    proposals.reject(db, first.proposal.id, "No")
    again = propose_memory(db, [lesson_a, lesson_b], text="uses 20/50 EMA on daily")
    assert again.outcome == "suppressed"


def test_new_lesson_without_a_quote_does_not_lift_a_rejection(db: Session, user_id: int) -> None:
    lesson_a = make_lesson(db, user_id)
    first = propose_memory(db, [lesson_a], text="uses 20/50 EMA on daily")
    assert first.proposal is not None
    proposals.reject(db, first.proposal.id, "No")
    fresh = make_lesson(db, user_id, "Fresh lesson")
    again = proposals.create(
        db,
        "memory",
        title="EMA",
        content={"memory": "uses 20/50 EMA on daily"},
        evidence=[{"lesson_id": lesson_a, "quote": "x"}, {"lesson_id": fresh}],
    )
    assert again.outcome == "suppressed"


def test_new_quoted_lesson_after_the_rejection_lifts_it(db: Session, user_id: int) -> None:
    lesson_a = make_lesson(db, user_id)
    first = propose_memory(db, [lesson_a], text="uses 20/50 EMA on daily")
    assert first.proposal is not None
    proposals.reject(db, first.proposal.id, "Not yet")
    fresh = make_lesson(db, user_id, "Fresh lesson")
    again = propose_memory(db, [lesson_a, fresh], text="uses 20/50 EMA on daily")
    assert again.outcome == "created" and again.proposal is not None
    previous = again.proposal.evidence["previously_rejected"]
    assert previous == {
        "proposal_id": first.proposal.id,
        "status": "rejected",
        "reason": "Not yet",
        "new_lesson_ids": [fresh],
    }


def test_rejected_best_practice_needs_the_rule_met_by_new_lessons(
    db: Session, user_id: int
) -> None:
    ids = make_lessons(db, user_id, 3)
    first = propose_best_practice(db, ids)
    assert first.proposal is not None
    proposals.reject(db, first.proposal.id, "Only for NIFTY")
    one = make_lesson(db, user_id, "One more")
    assert propose_best_practice(db, [*ids, one]).outcome == "suppressed"
    important = make_lesson(db, user_id, "Key lesson", important=True)
    lifted = propose_best_practice(db, [*ids, important])
    assert lifted.outcome == "created"


def test_removed_memory_comes_back_only_with_new_lessons(
    db: Session, user_id: int, tmp_path: Path
) -> None:
    store = memory_store(tmp_path)
    lesson = make_lesson(db, user_id)
    first = propose_memory(db, [lesson])
    assert first.proposal is not None
    approved = proposals.approve(db, first.proposal.id, memory_store=store)
    memory_mod.delete_memory(db, store, approved.result_ref["memory_id"])
    blocked = propose_memory(db, [lesson])
    assert blocked.outcome == "suppressed"
    assert "approved and later removed" in (blocked.reason or "")
    fresh = make_lesson(db, user_id, "Fresh")
    back = propose_memory(db, [lesson, fresh])
    assert back.outcome == "created" and back.proposal is not None
    assert back.proposal.evidence["previously_rejected"]["status"] == "approved"


# Finding 4: a decision in another session wins over a stale merge.


def test_decision_in_another_session_is_not_overwritten_by_a_merge(
    db: Session, user_id: int, session_factory: sessionmaker[Session]
) -> None:
    lesson_a = make_lesson(db, user_id)
    first = propose_memory(db, [lesson_a], text="uses 20/50 EMA on daily")
    assert first.proposal is not None
    assert first.proposal.status == "pending"  # loaded in the run's session

    with session_factory() as page:
        proposals.reject(page, first.proposal.id, "Never")

    lesson_b = make_lesson(db, user_id, "Second lesson")
    again = propose_memory(db, [lesson_a, lesson_b], text="uses 20/50 EMA on daily")
    assert again.outcome != "merged"

    with session_factory() as check:
        row = check.get(Proposal, first.proposal.id)
        assert row is not None and row.status == "rejected"
        assert row.evidence["count"] == 1  # lesson B was never written onto it


# Findings 6, 12, 22: the edited text dedupes against the approved item.


def test_edited_text_is_recognised_as_approved(db: Session, user_id: int, tmp_path: Path) -> None:
    store = memory_store(tmp_path)
    lesson = make_lesson(db, user_id)
    first = propose_memory(db, [lesson], text="uses 20/50 EMA on daily")
    assert first.proposal is not None
    row = proposals.edit_and_approve(
        db, first.proposal.id, content={"memory": "uses 9/21 EMA on daily"}, memory_store=store
    )
    assert row.edited_fingerprint and row.edited_fingerprint != row.fingerprint
    again = propose_memory(db, [lesson, make_lesson(db, user_id)], text="uses 9/21 EMA on daily")
    assert again.outcome == "duplicate" and again.existing_id == row.id
    original = propose_memory(
        db, [lesson, make_lesson(db, user_id)], text="uses 20/50 EMA on daily"
    )
    assert original.outcome == "duplicate"
    assert len(store.list()) == 1


def test_edited_best_practice_rules_dedupe(db: Session, user_id: int) -> None:
    ids = make_lessons(db, user_id, 3)
    first = propose_best_practice(db, ids, rules=["Rule A for zones."])
    assert first.proposal is not None
    proposals.edit_and_approve(db, first.proposal.id, content={"rules": ["Rule B for zones."]})
    again = propose_best_practice(db, ids, rules=["Rule B for zones."])
    assert again.outcome == "duplicate"


# Finding 15: an edit that changes nothing is an approval.


def test_unchanged_edit_is_a_plain_approval(db: Session, user_id: int, tmp_path: Path) -> None:
    store = memory_store(tmp_path)
    lesson = make_lesson(db, user_id)
    first = propose_memory(db, [lesson])
    assert first.proposal is not None
    row = proposals.edit_and_approve(
        db,
        first.proposal.id,
        title=first.proposal.title,
        content=dict(first.proposal.content),
        scope=first.proposal.scope,
        memory_store=store,
    )
    assert row.status == "approved"
    assert row.edit_distance is None and row.original_content is None


# Finding 25: a skill draft cannot be edited, through the service or the API.


def test_skill_draft_cannot_be_edited(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    result = proposals.create(
        db,
        "skill_draft",
        title="Weekly balance procedure",
        content={"name": "weekly-balance", "description": "d", "steps": ["one", "two"]},
        evidence=evidence(lesson),
    )
    assert result.proposal is not None
    with pytest.raises(proposals.ProposalStateError, match="kept or rejected until Phase 8"):
        proposals.edit_and_approve(db, result.proposal.id, content={"steps": ["changed"]})
    db.refresh(result.proposal)
    assert result.proposal.status == "pending"
    assert result.proposal.content["steps"] == ["one", "two"]


def test_rejected_listing_shows_what_was_proposed(db: Session, user_id: int) -> None:
    lesson = make_lesson(db, user_id)
    pref = _preference(db, [lesson], {"balance_min_touches": 3})
    assert pref.proposal is not None
    proposals.reject(db, pref.proposal.id, "no")
    (entry,) = proposals.rejected_fingerprints(db)
    assert entry["proposed"] == {"balance_min_touches": 3}
    assert entry["kind"] == "preference" and entry["reason"] == "no"
    assert db.scalar(select(Proposal).where(Proposal.status == "pending")) is None
