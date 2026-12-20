"""Best practices: v1 from a proposal, a new version per edit, enable/disable, scope, export."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from app.services.learning import best_practices, markdown, proposals
from app.services.learning.best_practices import BestPracticeNotFoundError
from app.services.learning.content import ProposalValidationError
from tests.fixtures.learning_fakes import make_lessons, make_user, propose_best_practice


@pytest.fixture
def practice_id(db: Session) -> str:
    user_id = make_user(db)
    ids = make_lessons(db, user_id, 3)
    result = propose_best_practice(db, ids)
    assert result.proposal is not None
    row = proposals.approve(db, result.proposal.id)
    return str(row.result_ref["best_practice_id"])


def test_v1_from_proposal_keeps_evidence_and_scope(db: Session, practice_id: str) -> None:
    data = best_practices.get(db, practice_id)
    assert data["current_version"] == 1 and data["enabled"] is True
    assert data["scope"]["timeframes"] == ["W"] and data["scope_label"] == "W, tags: balance_zone"
    assert data["current"]["evidence"]["count"] == 3
    assert [v["version"] for v in data["versions"]] == [1]


def test_edit_adds_a_version_and_keeps_the_old_one(db: Session, practice_id: str) -> None:
    edited = best_practices.edit(
        db, practice_id, rules=["Mark a balance zone only after 4 touches on both edges."]
    )
    assert edited["current_version"] == 2
    assert [v["version"] for v in edited["versions"]] == [2, 1]
    assert edited["current"]["rules"] == ["Mark a balance zone only after 4 touches on both edges."]
    # Evidence carries over; v1 is unchanged.
    assert edited["current"]["evidence"]["count"] == 3
    v1 = best_practices.get_version(db, practice_id, 1)
    assert "3 touches" in v1["rules"][0]


def test_rename_alone_is_not_a_version_but_scope_is(db: Session, practice_id: str) -> None:
    renamed = best_practices.edit(db, practice_id, title="Weekly balance (renamed)")
    assert renamed["title"] == "Weekly balance (renamed)" and renamed["current_version"] == 1
    rescoped = best_practices.edit(db, practice_id, scope={"timeframes": ["W", "M"]})
    assert rescoped["current_version"] == 2 and rescoped["scope"]["timeframes"] == ["M", "W"]


def test_edit_is_validated(db: Session, practice_id: str) -> None:
    with pytest.raises(ProposalValidationError):
        best_practices.edit(db, practice_id, rules=[])
    with pytest.raises(BestPracticeNotFoundError):
        best_practices.edit(db, "missing", title="x")


def test_enable_disable_and_scoped_listing(db: Session, practice_id: str) -> None:
    assert best_practices.set_enabled(db, practice_id, False)["enabled"] is False
    assert best_practices.list_best_practices(db, enabled_only=True) == []
    assert len(best_practices.list_best_practices(db)) == 1
    best_practices.set_enabled(db, practice_id, True)
    weekly = best_practices.list_best_practices(db, timeframes=["W"])
    daily = best_practices.list_best_practices(db, timeframes=["D"])
    any_symbol = best_practices.list_best_practices(db, symbol="TCS")
    assert [p["id"] for p in weekly] == [practice_id]
    assert daily == []
    # The scope names no symbol, so it applies to every symbol.
    assert [p["id"] for p in any_symbol] == [practice_id]


def test_markdown_export_escapes_model_text(db: Session, practice_id: str) -> None:
    best_practices.edit(
        db,
        practice_id,
        title="# Heading <script>alert(1)</script>",
        rules=["[click](http://x) and `code` and *bold*"],
    )
    text = markdown.export_all(db)
    assert text.startswith("# Best practices\n")
    assert "<script>" not in text and "\\<script\\>" in text
    assert "\\[click\\]\\(http://x\\)" in text
    assert "\\`code\\`" in text
    assert "Lesson " in text and "(v2)" in text
