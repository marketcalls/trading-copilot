"""Lessons pages and API, the Teach mode toggle: login, CSRF, ownership, validation, escaping."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.models import Attachment
from app.db.models.lesson import Lesson, LessonAttachment, LessonItem
from app.services.lessons import capture
from app.services.lessons.summary import lesson_summaries, summarize
from tests.conftest import LoggedIn, create_admin, login_as
from tests.fixtures.lesson_fakes import (
    add_attachment,
    add_message,
    add_reading,
    drag_price,
    hline,
    make_session,
    propose,
    service,
)


def _factory(logged: LoggedIn) -> Any:
    app: FastAPI = logged.client.app  # type: ignore[assignment]
    return app.state.session_factory


def _make_lesson(logged: LoggedIn, *, explanation: str = "because the wick held") -> str:
    """A drag of an agent proposal, explained in the next turn with an image."""
    with _factory(logged)() as db:
        user_id = logged.user.id
        session = make_session(db, user_id)
        add_message(db, session, "user", "Find support")
        add_message(db, session, "assistant", "Support here.", run_id="run-1")
        svc = service()
        (created,) = propose(db, user_id, svc, [hline(label="Swing low support")])
        drag_price(db, user_id, svc, created, 10.0)
        user = add_message(db, session, "user", f"I moved it {explanation}.")
        answer = add_message(db, session, "assistant", "Noted.", run_id="run-2")
        image = add_attachment(db, user_id, user, caption="My <b>markup</b>")
        add_reading(db, image, answer)
        capture.on_turn_complete(db, answer.id)
        return str(db.scalars(select(Lesson.id)).one())


@pytest.fixture
def other(admin_client: LoggedIn, make_client: Any) -> LoggedIn:
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        user = create_admin(db, app.state.password_hasher, username="second")
    client: TestClient = make_client(app)
    return LoggedIn(client=client, user=user, csrf=login_as(client, user.id))


def _patch(logged: LoggedIn, lesson_id: str, body: Any, *, csrf: bool = True) -> Any:
    headers = {"X-CSRF-Token": logged.csrf} if csrf else {}
    return logged.client.patch(f"/api/lessons/{lesson_id}", json=body, headers=headers)


# Login and CSRF.


def test_lessons_need_a_login(client: TestClient) -> None:
    app: FastAPI = client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        create_admin(db, app.state.password_hasher)
    assert client.get("/api/lessons").status_code == 401
    assert client.get("/api/lessons/x").status_code == 401
    page = client.get("/lessons")
    assert page.status_code == 303 and page.headers["location"].startswith("/login")


def test_mutations_need_the_csrf_header(admin_client: LoggedIn) -> None:
    lesson_id = _make_lesson(admin_client)
    client = admin_client.client
    assert _patch(admin_client, lesson_id, {"important": True}, csrf=False).status_code == 403
    assert client.delete(f"/api/lessons/{lesson_id}").status_code == 403
    assert client.post(f"/lessons/{lesson_id}/delete").status_code == 403
    session_id = client.post(
        "/api/chat/sessions", json={}, headers={"X-CSRF-Token": admin_client.csrf}
    ).json()["id"]
    teach = client.post(f"/api/chat/sessions/{session_id}/teach", json={"on": True})
    assert teach.status_code == 403


# JSON API.


def test_list_and_detail(admin_client: LoggedIn) -> None:
    lesson_id = _make_lesson(admin_client)
    listing = admin_client.client.get("/api/lessons").json()
    assert listing["total"] == 1
    (row,) = listing["lessons"]
    assert row["id"] == lesson_id and row["counts"] == {"edit": 1, "image": 1}
    assert row["image_count"] == 1 and "wick held" in row["explanation_preview"]
    detail = admin_client.client.get(f"/api/lessons/{lesson_id}").json()
    assert detail["title"] == "Corrected Swing low support"
    assert [i["kind"] for i in detail["items"]] == ["edit", "image"]
    rows = detail["items"][0]["diff_rows"]
    assert rows[0]["price"] == pytest.approx(10.0, abs=0.05) and rows[0]["atr"] is not None
    (net,) = detail["net_diffs"]
    assert net["edits"] == 1 and net["rows"][0]["price"] == pytest.approx(10.0, abs=0.05)
    (image,) = detail["attachments"]
    assert image["thumb_url"].startswith("/attachments/") and image["reading"]["markings"]
    assert not any("path" in key for key in image)
    assert detail["user_messages"][0]["text"].startswith("I moved it")
    assert detail["agent_message"]["model"]["slug"] == "fake-vision-model"


def test_list_filters(admin_client: LoggedIn) -> None:
    lesson_id = _make_lesson(admin_client)
    client = admin_client.client
    assert client.get("/api/lessons", params={"status": "reviewed"}).json()["total"] == 0
    assert client.get("/api/lessons", params={"important": "1"}).json()["total"] == 0
    assert client.get("/api/lessons", params={"teach": "0"}).json()["total"] == 1
    assert client.get("/api/lessons", params={"symbol": "reliance"}).json()["total"] == 1
    assert client.get("/api/lessons", params={"status": "bogus"}).status_code == 400
    _patch(admin_client, lesson_id, {"important": True, "status": "reviewed"})
    assert client.get("/api/lessons", params={"important": "true"}).json()["total"] == 1


def test_patch_updates_and_validates(admin_client: LoggedIn) -> None:
    lesson_id = _make_lesson(admin_client)
    response = _patch(
        admin_client,
        lesson_id,
        {"title": "  Support sits at the wick  ", "explanation": "Wicks count.", "important": True},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["title"] == "Support sits at the wick"
    assert body["explanation"] == "Wicks count." and body["important"] is True
    for bad in (
        {"status": "done"},
        {"title": ""},
        {"title": 5},
        {"important": "yes"},
        {"explanation": ["x"]},
        {"owner": 2},
        [1, 2],
    ):
        assert _patch(admin_client, lesson_id, bad).status_code == 400, bad
    huge = {"explanation": "x" * 70_000}
    assert _patch(admin_client, lesson_id, huge).status_code == 413
    assert _patch(admin_client, "missing", {"important": True}).status_code == 404


def test_delete_keeps_the_images(admin_client: LoggedIn) -> None:
    lesson_id = _make_lesson(admin_client)
    client = admin_client.client
    response = client.delete(
        f"/api/lessons/{lesson_id}", headers={"X-CSRF-Token": admin_client.csrf}
    )
    assert response.status_code == 204
    assert client.get(f"/api/lessons/{lesson_id}").status_code == 404
    with _factory(admin_client)() as db:
        assert db.scalars(select(LessonItem)).all() == []
        assert db.scalars(select(LessonAttachment)).all() == []
        assert len(db.scalars(select(Attachment)).all()) == 1


def test_another_users_lesson_is_not_found(admin_client: LoggedIn, other: LoggedIn) -> None:
    lesson_id = _make_lesson(admin_client)
    assert other.client.get(f"/api/lessons/{lesson_id}").status_code == 404
    assert other.client.get("/api/lessons").json()["total"] == 0
    assert _patch(other, lesson_id, {"important": True}).status_code == 404
    deleted = other.client.delete(f"/api/lessons/{lesson_id}", headers={"X-CSRF-Token": other.csrf})
    assert deleted.status_code == 404
    assert other.client.get(f"/lessons/{lesson_id}").status_code == 404
    assert admin_client.client.get(f"/api/lessons/{lesson_id}").status_code == 200


# Pages.


def test_lessons_page_lists_and_escapes(admin_client: LoggedIn) -> None:
    lesson_id = _make_lesson(admin_client)
    _patch(admin_client, lesson_id, {"title": "<script>alert(1)</script> zone"})
    page = admin_client.client.get("/lessons")
    assert page.status_code == 200
    assert f'href="/lessons/{lesson_id}"' in page.text
    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;" in page.text
    assert 'aria-current="page">Lessons<' in page.text


def test_empty_lessons_page(admin_client: LoggedIn) -> None:
    page = admin_client.client.get("/lessons")
    assert page.status_code == 200 and 'data-testid="lessons-empty"' in page.text


def test_detail_page_shows_diffs_images_and_reading(admin_client: LoggedIn) -> None:
    lesson_id = _make_lesson(admin_client)
    page = admin_client.client.get(f"/lessons/{lesson_id}")
    assert page.status_code == 200
    text = page.text
    assert 'data-testid="diff-table"' in text
    assert "+10.00" in text or "+9.95" in text or "+10.05" in text
    assert "/attachments/" in text and "/thumb" in text
    assert "My &lt;b&gt;markup&lt;/b&gt;" in text and "<b>markup</b>" not in text
    assert "estimated from the image" in text
    assert "<script>" not in text.split("</head>", 1)[1]
    assert admin_client.client.get("/lessons/missing").status_code == 404


def test_edit_form_htmx_and_plain(admin_client: LoggedIn) -> None:
    lesson_id = _make_lesson(admin_client)
    client = admin_client.client
    form = {"title": "New title", "explanation": "Edited.", "status": "reviewed", "important": "1"}
    htmx = client.post(
        f"/lessons/{lesson_id}/edit",
        data=form,
        headers={"X-CSRF-Token": admin_client.csrf, "HX-Request": "true"},
    )
    assert htmx.status_code == 200 and "Saved" in htmx.text
    detail = client.get(f"/api/lessons/{lesson_id}").json()
    assert (detail["title"], detail["status"], detail["important"]) == (
        "New title",
        "reviewed",
        True,
    )
    plain = client.post(
        f"/lessons/{lesson_id}/edit",
        data={**form, "important": ""},
        headers={"X-CSRF-Token": admin_client.csrf},
    )
    assert plain.status_code == 303 and plain.headers["location"] == f"/lessons/{lesson_id}"
    assert client.get(f"/api/lessons/{lesson_id}").json()["important"] is False
    bad = client.post(
        f"/lessons/{lesson_id}/edit",
        data={**form, "status": "nope"},
        headers={"X-CSRF-Token": admin_client.csrf, "HX-Request": "true"},
    )
    assert bad.status_code == 400 and "status must be one of" in bad.text


def test_delete_form(admin_client: LoggedIn) -> None:
    lesson_id = _make_lesson(admin_client)
    response = admin_client.client.post(
        f"/lessons/{lesson_id}/delete",
        headers={"X-CSRF-Token": admin_client.csrf, "HX-Request": "true"},
    )
    assert response.status_code == 204 and response.headers["hx-redirect"] == "/lessons"
    assert admin_client.client.get(f"/api/lessons/{lesson_id}").status_code == 404


# Teach mode toggle.


def test_teach_toggle(admin_client: LoggedIn, other: LoggedIn) -> None:
    client = admin_client.client
    headers = {"X-CSRF-Token": admin_client.csrf}
    session_id = client.post("/api/chat/sessions", json={}, headers=headers).json()["id"]
    assert client.get(f"/api/chat/sessions/{session_id}").json()["teach_mode"] is False
    on = client.post(f"/api/chat/sessions/{session_id}/teach", json={"on": True}, headers=headers)
    assert on.status_code == 200
    assert on.json() == {"session_id": session_id, "teach_mode": True}
    assert client.get(f"/api/chat/sessions/{session_id}").json()["teach_mode"] is True
    off = client.post(f"/api/chat/sessions/{session_id}/teach", json={"on": False}, headers=headers)
    assert off.json()["teach_mode"] is False
    for bad in ({}, {"on": "yes"}, {"on": 1}):
        response = client.post(f"/api/chat/sessions/{session_id}/teach", json=bad, headers=headers)
        assert response.status_code == 400, bad
    foreign = other.client.post(
        f"/api/chat/sessions/{session_id}/teach", json={"on": True},
        headers={"X-CSRF-Token": other.csrf},
    )  # fmt: skip
    assert foreign.status_code == 404


# Summary for agent context.


def test_summary_is_compact_and_carries_the_numbers(admin_client: LoggedIn) -> None:
    lesson_id = _make_lesson(admin_client)
    detail = admin_client.client.get(f"/api/lessons/{lesson_id}").json()
    text = summarize(detail)
    assert text.startswith('Lesson "Corrected Swing low support" (RELIANCE NSE D; open)')
    assert "- Dragged Swing low support" in text
    assert "net change: point 1:" in text and "ATR" in text
    assert "Explanation: I moved it because the wick held." in text
    assert "Image: My <b>markup</b>; agent read 1 marking(s)" in text
    assert len(summarize(detail, max_chars=200)) <= 200
    with _factory(admin_client)() as db:
        (one,) = lesson_summaries(db, admin_client.user.id, symbol="RELIANCE")
        assert one == text
        assert lesson_summaries(db, admin_client.user.id, symbol="INFY") == []
