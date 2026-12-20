"""Attachments API: login, CSRF, ownership across users, safe file headers, no path access."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.db.models import Attachment
from tests.conftest import LoggedIn, create_admin, login_as
from tests.fixtures import image_files as files


def _upload(
    logged: LoggedIn,
    items: list[tuple[str, bytes, str]],
    data: dict[str, Any] | None = None,
    *,
    csrf: bool = True,
) -> Any:
    headers = {"X-CSRF-Token": logged.csrf} if csrf else {}
    return logged.client.post(
        "/api/attachments",
        files=[("files", item) for item in items],
        data=data or {},
        headers=headers,
    )


def _one(logged: LoggedIn, data: bytes = b"", **form: Any) -> dict[str, Any]:
    response = _upload(logged, [("chart.png", data or files.png(), "image/png")], form)
    assert response.status_code == 201, response.text
    return response.json()["attachments"][0]


@pytest.fixture
def other(admin_client: LoggedIn, make_client: Any) -> LoggedIn:
    """A second user with their own session (ownership checks)."""
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        user = create_admin(db, app.state.password_hasher, username="second")
    client: TestClient = make_client(app)
    csrf = login_as(client, user.id)
    return LoggedIn(client=client, user=user, csrf=csrf)


# Auth and CSRF.


def test_every_route_needs_a_login(client: TestClient, admin_client: LoggedIn) -> None:
    item = _one(admin_client)
    anonymous = TestClient(client.app, base_url="http://127.0.0.1:8100", follow_redirects=False)
    assert anonymous.post(
        "/api/attachments", files={"files": ("a.png", files.png())}
    ).status_code in (
        401,
        403,
    )
    for kind in ("original", "thumb", "llm"):
        response = anonymous.get(f"/attachments/{item['id']}/{kind}")
        assert response.status_code in (303, 401), kind
        assert response.content[:8] != files.png()[:8]
    assert anonymous.patch(f"/api/attachments/{item['id']}", json={}).status_code in (401, 403)
    assert anonymous.delete(f"/api/attachments/{item['id']}").status_code in (401, 403)


def test_mutations_need_the_csrf_header(admin_client: LoggedIn) -> None:
    response = _upload(admin_client, [("a.png", files.png(), "image/png")], csrf=False)
    assert response.status_code == 403
    item = _one(admin_client)
    client = admin_client.client
    assert client.patch(f"/api/attachments/{item['id']}", json={"caption": "x"}).status_code == 403
    assert client.delete(f"/api/attachments/{item['id']}").status_code == 403


# Upload.


def test_upload_several_images_with_caption_and_links(admin_client: LoggedIn) -> None:
    response = _upload(
        admin_client,
        [
            ("one.png", files.png(), "image/png"),
            ("two.jpg", files.jpeg(), "image/jpeg"),
            ("three.webp", files.webp(), "image/webp"),
        ],
        {
            "caption": "the zone I meant",
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "timeframe": "D",
            "range_from": "1700000000",
            "range_to": "1710000000",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["errors"] == []
    items = body["attachments"]
    assert [i["mime"] for i in items] == ["image/png", "image/jpeg", "image/webp"]
    for item in items:
        assert set(item) >= {"id", "url", "thumb_url", "width", "height", "mime", "bytes"}
        assert {"sha256", "deduplicated", "caption"} <= set(item)
        assert item["caption"] == "the zone I meant"
        assert (item["symbol"], item["exchange"], item["timeframe"]) == ("RELIANCE", "NSE", "D")
        assert item["range_from"] == 1_700_000_000
        assert "path" not in item


def test_spoofed_declared_type_is_decided_by_the_bytes(admin_client: LoggedIn) -> None:
    # PNG bytes declared as GIF: stored as PNG.
    item = _one(admin_client, files.png())
    assert item["mime"] == "image/png"
    response = _upload(admin_client, [("x.png", files.HTML, "image/png")])
    assert response.status_code == 415
    assert response.json()["errors"][0]["error_type"] == "unsupported_type"
    response = _upload(admin_client, [("x.gif", files.png(), "image/gif")])
    assert response.status_code == 201
    assert response.json()["attachments"][0]["mime"] == "image/png"


def test_svg_and_gif_are_refused(admin_client: LoggedIn) -> None:
    for name, data, mime in (
        ("x.svg", files.SVG, "image/svg+xml"),
        ("x.gif", files.gif(), "image/gif"),
    ):
        response = _upload(admin_client, [(name, data, mime)])
        assert response.status_code == 415, name
        assert response.json()["attachments"] == []


def test_mixed_upload_reports_per_file_errors(admin_client: LoggedIn) -> None:
    response = _upload(
        admin_client,
        [("ok.png", files.png(), "image/png"), ("bad.svg", files.SVG, "image/svg+xml")],
    )
    assert response.status_code == 201
    body = response.json()
    assert len(body["attachments"]) == 1
    assert body["errors"][0]["index"] == 1
    assert body["errors"][0]["name"] == "bad.svg"


def test_too_many_files_and_too_large(admin_client: LoggedIn) -> None:
    from app.services.attachments.limits import save_limits

    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        save_limits(db, {"max_files_per_message": 2, "max_file_mb": 0.01})
    response = _upload(admin_client, [(f"{i}.png", files.png(), "image/png") for i in range(3)])
    assert response.status_code == 413
    assert response.json()["error_type"] == "too_many_files"
    response = _upload(admin_client, [("big.png", files.noisy_png(100, 100), "image/png")])
    assert response.status_code == 413
    assert response.json()["errors"][0]["error_type"] == "too_large"


def test_upload_needs_multipart(admin_client: LoggedIn) -> None:
    response = admin_client.client.post(
        "/api/attachments", json={"files": []}, headers={"X-CSRF-Token": admin_client.csrf}
    )
    assert response.status_code == 400


def test_same_bytes_are_deduplicated(admin_client: LoggedIn) -> None:
    first = _one(admin_client, files.png())
    second = _one(admin_client, files.png())
    assert first["id"] != second["id"]
    assert first["deduplicated"] is False and second["deduplicated"] is True
    assert first["sha256"] == second["sha256"]


# Files and headers.


@pytest.mark.parametrize("kind", ["original", "thumb", "llm"])
def test_files_are_served_with_safe_headers(admin_client: LoggedIn, kind: str) -> None:
    item = _one(admin_client, files.jpeg(exif=True))
    response = admin_client.client.get(f"/attachments/{item['id']}/{kind}")
    assert response.status_code == 200
    headers = response.headers
    assert headers["content-type"] == "image/jpeg"
    assert headers["x-content-type-options"] == "nosniff"
    disposition = headers["content-disposition"]
    assert disposition.startswith("inline")
    assert f"image-{item['id'][:8]}" in disposition
    assert "chart" not in disposition  # never the uploaded file name
    assert headers["cache-control"].startswith("private")
    assert headers["cross-origin-resource-policy"] == "same-origin"
    if kind == "original":
        assert response.content == files.jpeg(exif=True)
    else:
        assert b"TestCam" not in response.content


def test_png_copies_have_their_own_type(admin_client: LoggedIn) -> None:
    item = _one(admin_client, files.png())
    client = admin_client.client
    assert client.get(item["url"]).headers["content-type"] == "image/png"
    assert client.get(item["thumb_url"]).headers["content-type"] == "image/jpeg"
    assert client.get(f"/attachments/{item['id']}/llm").headers["content-type"] == "image/png"


def test_cross_site_fetch_is_refused(admin_client: LoggedIn) -> None:
    item = _one(admin_client)
    response = admin_client.client.get(item["url"], headers={"Sec-Fetch-Site": "same-site"})
    assert response.status_code == 403
    ok = admin_client.client.get(item["url"], headers={"Sec-Fetch-Site": "same-origin"})
    assert ok.status_code == 200


def test_files_cannot_be_fetched_by_path(admin_client: LoggedIn) -> None:
    item = _one(admin_client)
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        row = db.get(Attachment, item["id"])
        assert row is not None
        path = row.path
    client = admin_client.client
    for url in (
        f"/attachments/{path}",
        f"/uploads/{path}",
        f"/data/uploads/{path}",
        f"/static/../data/uploads/{path}",
        f"/static/uploads/{path}",
        f"/attachments/{item['id']}/..%2F..%2Fcopilot.db",
        f"/attachments/{item['id']}/path",
        "/attachments/../copilot.db/original",
    ):
        response = client.get(url)
        assert response.status_code in (404, 400, 405), (url, response.status_code)
        assert not response.content.startswith(b"\x89PNG"), url


def test_unknown_ids_are_404(admin_client: LoggedIn) -> None:
    client = admin_client.client
    assert client.get("/attachments/not-an-id/original").status_code == 404
    missing = "00000000-0000-4000-8000-000000000000"
    assert client.get(f"/attachments/{missing}/thumb").status_code == 404


# Ownership across users.


def test_another_user_cannot_see_edit_or_delete(admin_client: LoggedIn, other: LoggedIn) -> None:
    item = _one(admin_client)
    for kind in ("original", "thumb", "llm"):
        assert other.client.get(f"/attachments/{item['id']}/{kind}").status_code == 404
    patched = other.client.patch(
        f"/api/attachments/{item['id']}",
        json={"caption": "mine"},
        headers={"X-CSRF-Token": other.csrf},
    )
    assert patched.status_code == 404
    deleted = other.client.delete(
        f"/api/attachments/{item['id']}", headers={"X-CSRF-Token": other.csrf}
    )
    assert deleted.status_code == 404
    # The owner still has it, unchanged.
    assert admin_client.client.get(item["url"]).status_code == 200


def test_another_user_cannot_send_my_attachment(admin_client: LoggedIn, other: LoggedIn) -> None:
    item = _one(admin_client)
    session = other.client.post(
        "/api/chat/sessions", json={}, headers={"X-CSRF-Token": other.csrf}
    ).json()["id"]
    response = other.client.post(
        f"/api/chat/{session}/messages",
        json={"text": "look", "attachment_ids": [item["id"]]},
        headers={"X-CSRF-Token": other.csrf},
    )
    assert response.status_code == 404


# Edit and delete.


def test_patch_caption_and_links(admin_client: LoggedIn) -> None:
    item = _one(admin_client)
    response = admin_client.client.patch(
        f"/api/attachments/{item['id']}",
        json={"caption": "upper edge at 22600", "symbol": "NIFTY", "exchange": "NSE_INDEX"},
        headers={"X-CSRF-Token": admin_client.csrf},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["caption"] == "upper edge at 22600"
    assert body["symbol"] == "NIFTY"
    bad = admin_client.client.patch(
        f"/api/attachments/{item['id']}",
        json={"symbol": "<b>", "exchange": "NSE"},
        headers={"X-CSRF-Token": admin_client.csrf},
    )
    assert bad.status_code == 400


def test_delete_only_while_unsent(admin_client: LoggedIn) -> None:
    from app.db.base import utcnow

    item = _one(admin_client)
    client = admin_client.client
    headers = {"X-CSRF-Token": admin_client.csrf}
    assert client.delete(f"/api/attachments/{item['id']}", headers=headers).status_code == 200
    assert client.get(item["url"]).status_code == 404

    sent = _one(admin_client, files.jpeg())
    app: FastAPI = client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        row = db.get(Attachment, sent["id"])
        assert row is not None
        row.sent_at = utcnow()
        db.commit()
    response = client.delete(f"/api/attachments/{sent['id']}", headers=headers)
    assert response.status_code == 409
    assert response.json()["error_type"] == "already_sent"
