"""Route-level review fixes: damaged EXIF in a batch, the limits route, the
settings panels, the resend copies, the lesson heading refresh, HEIC display."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.db.models import Attachment, ChatMessage
from app.db.models.attachment import Attachment as AttachmentRow
from app.db.models.lesson import Lesson, LessonAttachment
from app.services.attachments.limits import load_limits
from app.services.lessons.settings import load_capture_settings
from tests.conftest import LoggedIn
from tests.fakes.fake_responses import text
from tests.fixtures import image_files as files
from tests.integration.test_chat_api import SERIES, Wired
from tests.integration.test_chat_api import wired as wired


def _upload(logged: LoggedIn, items: list[tuple[str, bytes, str]]) -> Any:
    return logged.client.post(
        "/api/attachments",
        files=[("files", item) for item in items],
        headers={"X-CSRF-Token": logged.csrf},
    )


# 1. A damaged EXIF block is not a 500 and the batch is stored.


def test_batch_with_damaged_exif_is_stored(admin_client: LoggedIn) -> None:
    response = _upload(
        admin_client,
        [
            ("good.png", files.png(), "image/png"),
            ("bad.png", files.png_bad_exif(), "image/png"),
            ("bad.webp", files.webp_bad_exif(), "image/webp"),
        ],
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert len(body["attachments"]) == 3 and body["errors"] == []


# 6. The unsent quota answers 413 with a clear message.


def test_unsent_quota_is_a_413(admin_client: LoggedIn) -> None:
    app = admin_client.client.app
    first = _upload(admin_client, [("a.png", files.png(), "image/png")]).json()["attachments"][0]
    with app.state.session_factory() as db:  # type: ignore[attr-defined]
        row = db.get(Attachment, first["id"])
        row.bytes = 300 * 1024 * 1024
        db.commit()
    response = _upload(admin_client, [("b.png", files.png(9, 9), "image/png")])
    assert response.status_code == 413
    assert response.json()["error_type"] == "unsent_quota"


# 27. The limits route the composer falls back to exists.


def test_limits_route_needs_a_login_and_returns_the_limits(
    client: TestClient, admin_client: LoggedIn
) -> None:
    response = admin_client.client.get("/api/attachments/limits")
    assert response.status_code == 200
    body = response.json()
    assert body["max_files_per_message"] == 6
    assert body["max_unsent_mb"] == 200.0
    assert response.headers["cache-control"] == "no-store"
    anonymous = TestClient(client.app, base_url="http://127.0.0.1:8100", follow_redirects=False)
    assert anonymous.get("/api/attachments/limits").status_code in (303, 401)


# 18. Upload limits and lesson capture are settings with a form.


def test_settings_page_shows_both_panels_with_their_ranges(admin_client: LoggedIn) -> None:
    page = admin_client.client.get("/settings?tab=general").text
    assert 'data-testid="uploads-settings"' in page
    assert 'data-testid="lessons-settings"' in page
    assert 'action="/settings/uploads"' in page and 'action="/settings/lessons"' in page
    assert "Allowed: more than 0, at most 50." in page  # max_file_mb


def test_saving_upload_limits(admin_client: LoggedIn) -> None:
    client = admin_client.client
    form = {
        "max_file_mb": "20",
        "max_files_per_message": "10",
        "max_total_mb": "60",
        "max_pixels": "40000000",
        "llm_max_side": "2048",
        "thumb_max_side": "320",
        "llm_jpeg_quality": "85",
        "orphan_hours": "24",
        "max_unsent_mb": "300",
    }
    headers = {"X-CSRF-Token": admin_client.csrf, "HX-Request": "true"}
    response = client.post("/settings/uploads", data=form, headers=headers)
    assert response.status_code == 200, response.text
    assert "Image uploads saved." in response.text
    with client.app.state.session_factory() as db:  # type: ignore[attr-defined]
        limits = load_limits(db)
    assert limits.max_file_mb == 20 and limits.max_files_per_message == 10
    bad = client.post("/settings/uploads", data={**form, "max_file_mb": "500"}, headers=headers)
    assert bad.status_code == 400
    assert "input-error" in bad.text and "not saved" in bad.text
    with client.app.state.session_factory() as db:  # type: ignore[attr-defined]
        assert load_limits(db).max_file_mb == 20


def test_saving_lesson_capture_settings_and_csrf(admin_client: LoggedIn) -> None:
    client = admin_client.client
    form = {
        "window_seconds": "600",
        "explanation_window_seconds": "300",
        "teach_window_seconds": "900",
        "max_explanation_chars": "3000",
        "group_by_agent_message": "1",
    }
    assert client.post("/settings/lessons", data=form).status_code == 403  # no CSRF
    response = client.post(
        "/settings/lessons", data=form, headers={"X-CSRF-Token": admin_client.csrf}
    )
    assert response.status_code == 303
    with client.app.state.session_factory() as db:  # type: ignore[attr-defined]
        saved = load_capture_settings(db)
    assert saved.window_seconds == 600
    assert saved.group_by_agent_message is True
    assert saved.capture_accepts is False  # unchecked box


# 26. Resend copies are made only once the turn has begun.


def _count(w: Wired) -> int:
    with w.db() as db:
        return int(db.scalar(select(func.count()).select_from(AttachmentRow)) or 0)


def test_a_busy_or_refused_resend_leaves_no_copies(wired: Wired) -> None:
    response = wired.client.post(
        "/api/attachments",
        files=[("files", ("a.png", files.png(), "image/png"))],
        headers={"X-CSRF-Token": wired.logged.csrf},
    )
    ids = [i["id"] for i in response.json()["attachments"]]
    wired.fake.queue(text("I cannot see images."), text("Now I can."))
    session_id = wired.new_session()
    first = wired.turn(session_id, {"text": "look", "chart": SERIES, "attachment_ids": ids})
    answer_id = first[0][1]["message_id"]
    before = _count(wired)
    body = {"text": "look", "chart": SERIES, "attachment_ids": ids, "resend_of": answer_id}

    registry = wired.app.state.chat_turns
    running = registry.begin(session_id)
    try:
        busy = wired.post(f"/api/chat/{session_id}/messages", body)
        assert busy.status_code == 409
        assert _count(wired) == before
    finally:
        registry.end(running)
    too_long = wired.post(f"/api/chat/{session_id}/messages", {**body, "text": "x" * 200_000})
    assert too_long.status_code == 413
    assert _count(wired) == before

    wired.turn(session_id, body)
    assert _count(wired) == before + 1
    with wired.db() as db:
        last = db.scalars(
            select(ChatMessage)
            .where(ChatMessage.session_id == session_id, ChatMessage.role == "assistant")
            .order_by(ChatMessage.seq.desc())
        ).first()
        assert last is not None and last.context_trace["resend_of"] == answer_id


# 25. The lesson heading follows a title change.


def test_lesson_form_swaps_the_heading_and_title(admin_client: LoggedIn) -> None:
    app = admin_client.client.app
    with app.state.session_factory() as db:  # type: ignore[attr-defined]
        lesson = Lesson(
            id="11111111-1111-4111-8111-111111111111",
            user_id=admin_client.user.id,
            title="Old title",
            status="open",
            user_message_ids=[],
        )
        db.add(lesson)
        db.commit()
    page = admin_client.client.get(f"/lessons/{lesson.id}").text
    assert 'id="lesson-heading"' in page and "hx-swap-oob" not in page
    response = admin_client.client.post(
        f"/lessons/{lesson.id}/edit",
        data={"title": "New title", "explanation": "", "status": "open"},
        headers={"X-CSRF-Token": admin_client.csrf, "HX-Request": "true"},
    )
    assert response.status_code == 200
    assert '<h1 class="page-title" id="lesson-heading" hx-swap-oob="true">New title</h1>' in (
        response.text
    )
    assert "<title>New title | Trading Copilot</title>" in response.text


# 22. A HEIC image is shown through its LLM copy on the lesson page.


def test_lesson_page_shows_heic_through_the_llm_copy(admin_client: LoggedIn) -> None:
    app = admin_client.client.app
    uid = admin_client.user.id
    with app.state.session_factory() as db:  # type: ignore[attr-defined]
        row = Attachment(
            id="22222222-2222-4222-8222-222222222222",
            user_id=uid,
            path="2026/12/x.heic",
            thumbnail_path="2026/12/x.thumb.jpg",
            llm_path="2026/12/x.llm.jpg",
            mime="image/heic",
            width=10,
            height=10,
            bytes=10,
            sha256="a" * 64,
        )
        lesson = Lesson(
            id="33333333-3333-4333-8333-333333333333",
            user_id=uid,
            title="Phone photo",
            status="open",
            user_message_ids=[],
        )
        db.add_all([row, lesson])
        db.flush()
        db.add(LessonAttachment(lesson_id=lesson.id, attachment_id=row.id))
        db.commit()
    page = admin_client.client.get(f"/lessons/{lesson.id}").text
    assert f'data-lightbox="/attachments/{row.id}/llm"' in page
    assert f'href="/attachments/{row.id}/original" download' in page
