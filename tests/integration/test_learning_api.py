"""The Learning JSON API: approve, edit then approve, reject, undo, best practices, memories.

Proposals are queued through the real proposals service and decided through
the routes, so the approval gate is tested the way the page uses it. The
memory store is the real Agno MemoryManager on the test data dir.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Proposal
from app.services.analysis.prefs import get_analysis_prefs
from app.services.learning import proposals
from app.services.learning.memory_store import memory_store_for
from tests.conftest import LoggedIn
from tests.fixtures.learning_fakes import (
    evidence,
    make_lesson,
    make_lessons,
    propose_best_practice,
    propose_memory,
)

HOSTILE = '<script>alert("x")</script>'


def _factory(logged: LoggedIn) -> Callable[[], Session]:
    app: FastAPI = logged.client.app  # type: ignore[assignment]
    return app.state.session_factory  # type: ignore[no-any-return]


def _settings(logged: LoggedIn) -> Settings:
    app: FastAPI = logged.client.app  # type: ignore[assignment]
    return app.state.settings  # type: ignore[no-any-return]


def _post(logged: LoggedIn, path: str, body: dict[str, Any] | None = None) -> Any:
    return logged.client.post(path, json=body or {}, headers={"X-CSRF-Token": logged.csrf})


def _queue(logged: LoggedIn) -> dict[str, str]:
    """A memory, a best practice, a preference change and a skill draft, all pending."""
    with _factory(logged)() as db:
        lessons = make_lessons(db, logged.user.id, 3)
        important = make_lesson(db, logged.user.id, "20/50 EMA", important=True)
        memory = propose_memory(db, [important])
        practice = propose_best_practice(db, lessons)
        preference = proposals.create(
            db,
            "preference",
            title="Balance zones need 3 touches",
            content={"changes": {"balance_touches": 3}},
            evidence=evidence(*lessons),
            confidence="high",
        )
        skill = proposals.create(
            db,
            "skill_draft",
            title="Weekly balance routine",
            content={
                "name": "weekly-balance-routine",
                "description": "Find weekly balance zones",
                "steps": ["1. Load the weekly chart", "2. Detect balance zones"],
            },
            evidence=evidence(*lessons),
            confidence="medium",
        )
        return {
            "memory": memory.proposal_id or "",
            "practice": practice.proposal_id or "",
            "preference": preference.proposal_id or "",
            "skill": skill.proposal_id or "",
        }


def test_routes_need_login(client: Any) -> None:
    for method, path in (
        ("get", "/api/learning/proposals"),
        ("get", "/api/learning/best-practices"),
        ("get", "/api/learning/memories"),
    ):
        response = getattr(client, method)(path, follow_redirects=False)
        assert response.status_code in (302, 303, 401)


def test_mutations_need_csrf(admin_client: LoggedIn) -> None:
    ids = _queue(admin_client)
    response = admin_client.client.post(f"/api/learning/proposals/{ids['memory']}/approve", json={})
    assert response.status_code == 403
    with _factory(admin_client)() as db:
        assert db.get(Proposal, ids["memory"]).status == "pending"  # type: ignore[union-attr]


def test_approve_each_kind(admin_client: LoggedIn) -> None:
    ids = _queue(admin_client)
    listed = admin_client.client.get("/api/learning/proposals?status=pending").json()
    assert {p["id"] for p in listed["proposals"]} == set(ids.values())

    memory = _post(admin_client, f"/api/learning/proposals/{ids['memory']}/approve")
    assert memory.status_code == 200, memory.text
    memory_id = memory.json()["result_ref"]["memory_id"]
    store = memory_store_for(_settings(admin_client).resolved_data_dir)
    assert store.get(memory_id) is not None

    practice = _post(admin_client, f"/api/learning/proposals/{ids['practice']}/approve")
    assert practice.status_code == 200
    bp_id = practice.json()["result_ref"]["best_practice_id"]
    bp = admin_client.client.get(f"/api/learning/best-practices/{bp_id}").json()
    assert bp["enabled"] is True and bp["current_version"] == 1

    pref = _post(admin_client, f"/api/learning/proposals/{ids['preference']}/approve")
    assert pref.status_code == 200
    with _factory(admin_client)() as db:
        assert get_analysis_prefs(db).balance_min_touches == 3

    skill = _post(admin_client, f"/api/learning/proposals/{ids['skill']}/approve")
    assert skill.status_code == 200
    assert skill.json()["result_ref"]["activated"] is False

    again = _post(admin_client, f"/api/learning/proposals/{ids['memory']}/approve")
    assert again.status_code == 409
    assert "already" in again.json()["detail"]


def test_edit_then_approve_measures_the_edit(admin_client: LoggedIn) -> None:
    ids = _queue(admin_client)
    response = _post(
        admin_client,
        f"/api/learning/proposals/{ids['practice']}/edit-approve",
        {
            "title": "Weekly balance zones",
            "content": {"body": "Edited", "rules": ["Three touches on both edges, weekly only."]},
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "edited"
    assert 0 < data["edit_distance"] <= 1
    assert data["original_content"]["content"]["rules"] != data["content"]["rules"]


def test_edit_with_invalid_content_is_refused(admin_client: LoggedIn) -> None:
    ids = _queue(admin_client)
    response = _post(
        admin_client,
        f"/api/learning/proposals/{ids['preference']}/edit-approve",
        {"content": {"changes": {"balance_touches": 999}}},
    )
    assert response.status_code == 422
    assert response.json()["detail"]
    with _factory(admin_client)() as db:
        assert db.get(Proposal, ids["preference"]).status == "pending"  # type: ignore[union-attr]


def test_reject_needs_a_reason_and_is_remembered(admin_client: LoggedIn) -> None:
    ids = _queue(admin_client)
    missing = _post(admin_client, f"/api/learning/proposals/{ids['skill']}/reject", {})
    assert missing.status_code == 422
    response = _post(
        admin_client, f"/api/learning/proposals/{ids['skill']}/reject", {"reason": HOSTILE}
    )
    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    with _factory(admin_client)() as db:
        rejected = proposals.rejected_fingerprints(db)
    assert [r["kind"] for r in rejected] == ["skill_draft"]


def test_undo_a_preference_change(admin_client: LoggedIn) -> None:
    ids = _queue(admin_client)
    with _factory(admin_client)() as db:
        before = get_analysis_prefs(db).balance_min_touches
    _post(admin_client, f"/api/learning/proposals/{ids['preference']}/approve")
    card = admin_client.client.get(f"/learning/partials/proposals/{ids['preference']}")
    assert 'data-action="undo-preference"' in card.text
    response = _post(admin_client, f"/api/learning/proposals/{ids['preference']}/undo")
    assert response.status_code == 200, response.text
    with _factory(admin_client)() as db:
        assert get_analysis_prefs(db).balance_min_touches == before
    card = admin_client.client.get(f"/learning/partials/proposals/{ids['preference']}")
    assert 'data-action="undo-preference"' not in card.text
    assert "undone" in card.text
    twice = _post(admin_client, f"/api/learning/proposals/{ids['preference']}/undo")
    assert twice.status_code == 409


def test_best_practice_edit_enable_disable(admin_client: LoggedIn) -> None:
    ids = _queue(admin_client)
    bp_id = _post(admin_client, f"/api/learning/proposals/{ids['practice']}/approve").json()[
        "result_ref"
    ]["best_practice_id"]
    headers = {"X-CSRF-Token": admin_client.csrf}
    edited = admin_client.client.patch(
        f"/api/learning/best-practices/{bp_id}",
        json={"title": "Weekly balance zones", "body": "v2", "rules": ["Rule two."]},
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["current_version"] == 2
    bad = admin_client.client.patch(
        f"/api/learning/best-practices/{bp_id}", json={"rules": "x"}, headers=headers
    )
    assert bad.status_code == 422
    off = _post(admin_client, f"/api/learning/best-practices/{bp_id}/disable")
    assert off.status_code == 200 and off.json()["enabled"] is False
    enabled = admin_client.client.get("/api/learning/best-practices?enabled=true").json()
    assert enabled["best_practices"] == []
    on = _post(admin_client, f"/api/learning/best-practices/{bp_id}/enable")
    assert on.json()["enabled"] is True
    assert admin_client.client.get("/api/learning/best-practices/nope").status_code == 404


def test_memory_edit_and_delete(admin_client: LoggedIn) -> None:
    ids = _queue(admin_client)
    memory_id = _post(admin_client, f"/api/learning/proposals/{ids['memory']}/approve").json()[
        "result_ref"
    ]["memory_id"]
    headers = {"X-CSRF-Token": admin_client.csrf}
    listed = admin_client.client.get("/api/learning/memories").json()["memories"]
    assert [m["id"] for m in listed] == [memory_id]
    edited = admin_client.client.patch(
        f"/api/learning/memories/{memory_id}",
        json={"memory": "Uses 20/50 EMA on daily, 200 on weekly", "topics": ["ema"]},
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["topics"] == ["ema"]
    store = memory_store_for(_settings(admin_client).resolved_data_dir)
    assert store.get(memory_id).memory.endswith("200 on weekly")  # type: ignore[union-attr]
    deleted = admin_client.client.delete(f"/api/learning/memories/{memory_id}", headers=headers)
    assert deleted.status_code == 204
    assert store.get(memory_id) is None
    assert admin_client.client.get(f"/api/learning/memories/{memory_id}").status_code == 404


@pytest.mark.parametrize("bad_id", ["..%2F..", "a" * 80, "x y"])
def test_bad_ids_are_not_found(admin_client: LoggedIn, bad_id: str) -> None:
    response = admin_client.client.get(f"/api/learning/proposals/{bad_id}")
    assert response.status_code == 404
