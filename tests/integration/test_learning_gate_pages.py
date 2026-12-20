"""What the Learning page tells the user before a click (review findings 1, 7, 8, 11, 13, 21, 23-26).

A preference card says the change is global; an evidence badge says
whether the earlier proposal was rejected or approved and removed; a quote
that is not the user's own words is labelled; a lesson cited without a
quote says so; a best practice's versions record their scope; a too-long
best practice is flagged; preference inputs carry their field type; the
API refuses to edit a skill draft.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app.db.models import BestPracticeVersion, Proposal
from app.services.learning import best_practices
from tests.conftest import LoggedIn
from tests.integration.test_learning_pages import _factory, _lesson, _proposal


def _evidence(lesson_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "lessons": [{"lesson_id": lesson_id, "quote": "three touches", "important": False}],
        "count": 1,
        "important": False,
        **extra,
    }


def test_preference_card_says_global_and_shows_where_it_was_seen(
    admin_client: LoggedIn,
) -> None:
    with _factory(admin_client)() as db:
        lesson = _lesson(db, admin_client.user.id, title="Touches")
        row = _proposal(
            db,
            kind="preference",
            content={"changes": {"zigzag_pct": 4.0}},
            evidence=_evidence(
                lesson.id,
                observed_on={"symbols": ["BANKNIFTY"], "timeframes": ["W"]},
            ),
            scope={"symbols": [], "exchanges": [], "timeframes": [], "task_tags": []},
        )
    html = admin_client.client.get(f"/learning/partials/proposals/{row.id}").text
    assert 'data-testid="preference-scope"' in html
    assert "All analyses (global setting)" in html
    assert 'data-testid="observed-on"' in html and "BANKNIFTY" in html
    # The float field keeps its type although 4.0 arrives as a whole number.
    assert 'data-type="float"' in html
    # No scope inputs on a preference: it cannot be narrowed.
    assert "data-scope-inputs" not in html


def test_badge_tells_rejected_from_approved_and_removed(admin_client: LoggedIn) -> None:
    with _factory(admin_client)() as db:
        lesson = _lesson(db, admin_client.user.id, title="Touches")
        removed = _proposal(
            db,
            kind="memory",
            content={"memory": "uses 20/50 EMA"},
            evidence=_evidence(
                lesson.id,
                previously_rejected={"proposal_id": "p", "status": "approved", "reason": None},
            ),
        )
        rejected = _proposal(
            db,
            kind="memory",
            content={"memory": "uses 9/21 EMA"},
            evidence=_evidence(
                lesson.id,
                previously_rejected={"proposal_id": "q", "status": "rejected", "reason": "No"},
            ),
        )
    html = admin_client.client.get(f"/learning/partials/proposals/{removed.id}").text
    assert "Approved before and later removed" in html and "Rejected before" not in html
    html = admin_client.client.get(f"/learning/partials/proposals/{rejected.id}").text
    assert "Rejected before" in html and "Your earlier reason: No" in html


def test_quote_author_and_missing_quote_are_shown(admin_client: LoggedIn) -> None:
    with _factory(admin_client)() as db:
        lesson = _lesson(db, admin_client.user.id, title="Notes")
        other = _lesson(db, admin_client.user.id, title="Bare")
        row = _proposal(
            db,
            kind="memory",
            content={"memory": "uses 20/50 EMA"},
            evidence={
                "lessons": [
                    {
                        "lesson_id": lesson.id,
                        "quote": "20 and 50 EMA",
                        "quote_source": "agent_note",
                        "important": False,
                    },
                    {"lesson_id": other.id, "quote": None, "important": False},
                ],
                "count": 2,
                "important": False,
            },
        )
    html = admin_client.client.get(f"/learning/partials/proposals/{row.id}").text
    assert "Quoted from an agent note, not your own words" in html
    assert 'data-testid="no-quote"' in html


def test_memory_and_best_practice_edit_forms_have_scope_inputs(admin_client: LoggedIn) -> None:
    with _factory(admin_client)() as db:
        lesson = _lesson(db, admin_client.user.id, title="Notes")
        row = _proposal(
            db,
            kind="memory",
            content={"memory": "uses 20/50 EMA"},
            evidence=_evidence(lesson.id),
        )
    html = admin_client.client.get(f"/learning/partials/proposals/{row.id}").text
    assert "data-scope-inputs" in html and 'name="scope_timeframes"' in html
    assert 'value="W"' in html


def _practice(admin_client: LoggedIn, **kwargs: Any) -> str:
    with _factory(admin_client)() as db:
        row = best_practices.create(
            db,
            title=kwargs.get("title", "Weekly balance zones"),
            body=kwargs.get("body", "Mark balance zones on the weekly."),
            rules=kwargs.get("rules", ["At least 3 touches on both edges."]),
            scope={"timeframes": ["W"]},
            evidence=None,
        )
        return row.id


def test_scope_only_edit_is_a_visible_version(admin_client: LoggedIn) -> None:
    bp_id = _practice(admin_client)
    with _factory(admin_client)() as db:
        best_practices.edit(db, bp_id, scope={"timeframes": ["D"]})
        versions = list(
            db.scalars(
                select(BestPracticeVersion)
                .where(BestPracticeVersion.best_practice_id == bp_id)
                .order_by(BestPracticeVersion.version)
            )
        )
        assert [v.scope["timeframes"] for v in versions] == [["W"], ["D"]]
        assert [v.title for v in versions] == ["Weekly balance zones"] * 2
        data = best_practices.get(db, bp_id)
        assert data["versions"][1]["scope_label"] == "W"
    html = admin_client.client.get(f"/learning/partials/best-practices/{bp_id}/versions").text
    assert "+ Scope: D" in html and "- Scope: W" in html


def test_too_long_best_practice_is_flagged(admin_client: LoggedIn) -> None:
    long_id = _practice(
        admin_client,
        body="Context. " * 400,
        rules=[f"Rule {i}: " + "touches on both edges " * 13 for i in range(12)],
    )
    short_id = _practice(admin_client, title="Short")
    html = admin_client.client.get(f"/learning/partials/best-practices/{long_id}").text
    assert 'data-testid="bp-too-large"' in html
    html = admin_client.client.get(f"/learning/partials/best-practices/{short_id}").text
    assert 'data-testid="bp-too-large"' not in html


def test_api_refuses_to_edit_a_skill_draft(admin_client: LoggedIn) -> None:
    with _factory(admin_client)() as db:
        lesson = _lesson(db, admin_client.user.id, title="Steps")
        row = _proposal(
            db,
            kind="skill_draft",
            content={"name": "weekly-balance", "description": "d", "steps": ["one", "two"]},
            evidence=_evidence(lesson.id),
        )
    response = admin_client.client.post(
        f"/api/learning/proposals/{row.id}/edit-approve",
        json={"title": "Changed", "content": {"steps": ["changed"]}},
        headers={"X-CSRF-Token": admin_client.csrf},
    )
    assert response.status_code in (400, 409), response.text
    with _factory(admin_client)() as db:
        stored = db.get(Proposal, row.id)
        assert stored is not None and stored.status == "pending"
        assert stored.content["steps"] == ["one", "two"]
