"""Personas over HTTP: the page, its HTMX actions, the JSON API and the chat picker.

Every route needs a login; every mutation needs the CSRF token (header or form
field). Persona text is escaped on the page.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.db.models import BestPractice, ChatSession
from app.db.models.persona import DEFAULT_PERSONA_ID
from app.services.learning import best_practices
from tests.conftest import LoggedIn

BODY: dict[str, Any] = {
    "name": "Swing coach",
    "role": "Swing trading coach",
    "tone": "direct",
    "verbosity": "concise",
    "risk_stance": "conservative",
    "focus": {"markets": ["Equities"], "styles": ["Swing"]},
    "always_rules": ["Start with the weekly trend"],
    "never_rules": ["Use jargon without explaining it"],
    "output_format": "checklist_brief",
}


def _headers(logged: LoggedIn, htmx: bool = False) -> dict[str, str]:
    headers = {"X-CSRF-Token": logged.csrf}
    if htmx:
        headers["HX-Request"] = "true"
    return headers


def _create(logged: LoggedIn, **overrides: Any) -> dict[str, Any]:
    response = logged.client.post(
        "/api/personas", json={**BODY, **overrides}, headers=_headers(logged)
    )
    assert response.status_code == 201, response.text
    data: dict[str, Any] = response.json()
    return data


# Auth and CSRF.


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/api/personas"),
        ("post", "/api/personas"),
        ("get", f"/api/personas/{DEFAULT_PERSONA_ID}"),
        ("patch", f"/api/personas/{DEFAULT_PERSONA_ID}"),
        ("delete", f"/api/personas/{DEFAULT_PERSONA_ID}"),
        ("post", f"/api/personas/{DEFAULT_PERSONA_ID}/default"),
        ("put", "/api/personas/scope"),
        ("put", "/api/chat/sessions/abc/persona"),
    ],
)
def test_the_api_needs_a_login(client: TestClient, method: str, path: str) -> None:
    response = getattr(client, method)(path)
    assert response.status_code in (401, 403)


def test_the_page_redirects_to_login(client: TestClient) -> None:
    response = client.get("/personas")
    assert response.status_code in (302, 303, 401)


@pytest.mark.parametrize(
    "method,path",
    [
        ("post", "/api/personas"),
        ("patch", f"/api/personas/{DEFAULT_PERSONA_ID}"),
        ("delete", f"/api/personas/{DEFAULT_PERSONA_ID}"),
        ("post", f"/api/personas/{DEFAULT_PERSONA_ID}/default"),
        ("put", "/api/personas/scope"),
        ("put", "/api/chat/sessions/abc/persona"),
        ("post", "/personas/save"),
        ("post", f"/personas/{DEFAULT_PERSONA_ID}/delete"),
        ("post", f"/personas/{DEFAULT_PERSONA_ID}/default"),
        ("post", f"/personas/{DEFAULT_PERSONA_ID}/scope"),
    ],
)
def test_mutations_need_the_csrf_token(admin_client: LoggedIn, method: str, path: str) -> None:
    kwargs: dict[str, Any] = {} if method == "delete" else {"json": BODY}
    response = getattr(admin_client.client, method)(path, **kwargs)
    assert response.status_code == 403


# The JSON API.


def test_list_has_the_seeded_default(admin_client: LoggedIn) -> None:
    body = admin_client.client.get("/api/personas").json()
    assert body["default_id"] == DEFAULT_PERSONA_ID
    assert [p["id"] for p in body["personas"]] == [DEFAULT_PERSONA_ID]


def test_create_read_update_delete(admin_client: LoggedIn) -> None:
    created = _create(admin_client)
    assert created["tone"] == "direct"
    assert created["focus"] == {"markets": ["Equities"], "styles": ["Swing"]}
    assert "Start with the weekly trend" in created["instructions"]
    assert "never place, modify or cancel orders" in created["instructions"]
    pid = created["id"]
    fetched = admin_client.client.get(f"/api/personas/{pid}").json()
    assert fetched["name"] == "Swing coach"
    patched = admin_client.client.patch(
        f"/api/personas/{pid}", json={**BODY, "tone": "friendly"}, headers=_headers(admin_client)
    )
    assert patched.status_code == 200 and patched.json()["tone"] == "friendly"
    made = admin_client.client.post(f"/api/personas/{pid}/default", headers=_headers(admin_client))
    assert made.json()["is_default"] is True
    # The default cannot be deleted; move the default back first.
    refused = admin_client.client.delete(f"/api/personas/{pid}", headers=_headers(admin_client))
    assert refused.status_code == 409
    admin_client.client.post(
        f"/api/personas/{DEFAULT_PERSONA_ID}/default", headers=_headers(admin_client)
    )
    deleted = admin_client.client.delete(f"/api/personas/{pid}", headers=_headers(admin_client))
    assert deleted.status_code == 200 and deleted.json()["deleted"] == pid
    assert admin_client.client.get(f"/api/personas/{pid}").status_code == 404


def test_validation_and_duplicates(admin_client: LoggedIn) -> None:
    bad = admin_client.client.post(
        "/api/personas", json={**BODY, "tone": "shouty"}, headers=_headers(admin_client)
    )
    assert bad.status_code == 400 and "tone" in bad.json()["fields"]
    _create(admin_client)
    dup = admin_client.client.post(
        "/api/personas", json={**BODY, "name": "SWING coach"}, headers=_headers(admin_client)
    )
    assert dup.status_code == 409 and dup.json()["fields"] == {"name": dup.json()["detail"]}
    not_json = admin_client.client.post(
        "/api/personas",
        content=b"name=x",
        headers={**_headers(admin_client), "Content-Type": "application/json"},
    )
    assert not_json.status_code == 400


def test_scope_api(admin_client: LoggedIn) -> None:
    pid = _create(admin_client)["id"]
    factory = admin_client.client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        practice = best_practices.create(
            db,
            title="Weekly first",
            body="b",
            rules=["r"],
            scope={},
            evidence={"lessons": [], "count": 0, "important": False},
        )
        practice_id = practice.id
    ok = admin_client.client.put(
        "/api/personas/scope",
        json={"kind": "best_practice", "item_id": practice_id, "persona_id": pid},
        headers=_headers(admin_client),
    )
    assert ok.status_code == 200 and ok.json()["persona_id"] == pid
    with factory() as db:
        assert db.get(BestPractice, practice_id).persona_scope == pid
    shared = admin_client.client.put(
        "/api/personas/scope",
        json={"kind": "best_practice", "item_id": practice_id, "persona_id": None},
        headers=_headers(admin_client),
    )
    assert shared.json()["persona_id"] is None
    bad = admin_client.client.put(
        "/api/personas/scope",
        json={"kind": "orders", "item_id": practice_id, "persona_id": pid},
        headers=_headers(admin_client),
    )
    assert bad.status_code == 400


# The chat picker.


def test_session_picker_stores_and_returns_the_persona(admin_client: LoggedIn) -> None:
    pid = _create(admin_client)["id"]
    created = admin_client.client.post("/api/chat/sessions", headers=_headers(admin_client)).json()
    assert created["session"]["persona_id"] == DEFAULT_PERSONA_ID
    sid = created["id"]
    changed = admin_client.client.put(
        f"/api/chat/sessions/{sid}/persona",
        json={"persona_id": pid},
        headers=_headers(admin_client),
    )
    assert changed.status_code == 200
    assert changed.json() == {
        "session_id": sid,
        "persona_id": pid,
        "persona": {"id": pid, "name": "Swing coach"},
    }
    body = admin_client.client.get(f"/api/chat/sessions/{sid}").json()
    assert body["session"]["persona_id"] == pid and body["persona_id"] == pid
    reset = admin_client.client.put(
        f"/api/chat/sessions/{sid}/persona",
        json={"persona_id": None},
        headers=_headers(admin_client),
    )
    assert reset.json()["persona_id"] == DEFAULT_PERSONA_ID
    missing = admin_client.client.put(
        f"/api/chat/sessions/{sid}/persona",
        json={"persona_id": "nope"},
        headers=_headers(admin_client),
    )
    assert missing.status_code == 404
    other_chat = admin_client.client.put(
        "/api/chat/sessions/not-a-chat/persona",
        json={"persona_id": pid},
        headers=_headers(admin_client),
    )
    assert other_chat.status_code == 404
    wrong_type = admin_client.client.put(
        f"/api/chat/sessions/{sid}/persona", json={"persona_id": 5}, headers=_headers(admin_client)
    )
    assert wrong_type.status_code == 400


def test_deleting_a_persona_moves_its_chats_to_the_default(admin_client: LoggedIn) -> None:
    pid = _create(admin_client)["id"]
    sid = admin_client.client.post("/api/chat/sessions", headers=_headers(admin_client)).json()[
        "id"
    ]
    admin_client.client.put(
        f"/api/chat/sessions/{sid}/persona",
        json={"persona_id": pid},
        headers=_headers(admin_client),
    )
    deleted = admin_client.client.delete(f"/api/personas/{pid}", headers=_headers(admin_client))
    assert deleted.json()["sessions"] == 1
    factory = admin_client.client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        assert db.get(ChatSession, sid).persona_id is None


def test_the_workspace_has_the_picker(admin_client: LoggedIn) -> None:
    html = admin_client.client.get("/workspace").text
    assert 'id="chat-persona"' in html and 'data-testid="chat-persona-row"' in html
    js = admin_client.client.get("/static/js/personas/picker.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]


# The page.


def test_the_page_lists_and_escapes(admin_client: LoggedIn) -> None:
    _create(admin_client, role="Coach <b>bold</b> & co")
    html = admin_client.client.get("/personas").text
    assert "Analyst (default)" in html and "Swing coach" in html
    assert "Coach &lt;b&gt;bold&lt;/b&gt; &amp; co" in html
    assert "<b>bold</b>" not in html
    assert 'href="/personas" class="nav-link' in html or 'href="/personas"' in html
    # Delete asks first through hx-confirm (the shared modal), never a native dialog.
    assert "hx-confirm=\"Delete the persona 'Swing coach'?" in html
    assert "<script>" not in html.split("</head>", 1)[1].split('<script type="module"')[0]


def test_htmx_save_create_and_field_errors(admin_client: LoggedIn) -> None:
    form = {
        "csrf_token": admin_client.csrf,
        "name": "Intraday scalper",
        "role": "",
        "tone": "neutral",
        "verbosity": "balanced",
        "risk_stance": "opportunistic",
        "markets": "Indices\nF&O",
        "styles": "Intraday",
        "always_rules": "Name the stop\nName the target",
        "never_rules": "",
        "output_format": "structured_brief",
    }
    created = admin_client.client.post("/personas/save", data=form, headers={"HX-Request": "true"})
    assert created.status_code == 200
    assert "Persona &#39;Intraday scalper&#39; created." in created.text
    assert 'hx-swap-oob="true"' in created.text
    listed = admin_client.client.get("/api/personas").json()["personas"]
    scalper = next(p for p in listed if p["name"] == "Intraday scalper")
    assert scalper["always_rules"] == ["Name the stop", "Name the target"]
    assert scalper["focus"]["markets"] == ["Indices", "F&O"]

    bad = admin_client.client.post(
        "/personas/save", data={**form, "name": "", "tone": "loud"}, headers={"HX-Request": "true"}
    )
    assert bad.status_code == 400
    assert 'data-testid="persona-error-name"' in bad.text
    assert 'data-testid="persona-error-tone"' in bad.text

    plain = admin_client.client.post("/personas/save", data={**form, "name": "Plain post"})
    assert plain.status_code == 303 and plain.headers["location"].startswith("/personas?edit=")


def test_htmx_default_delete_and_scope(admin_client: LoggedIn) -> None:
    pid = _create(admin_client)["id"]
    factory = admin_client.client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        practice_id = best_practices.create(
            db,
            title="Scoped practice",
            body="b",
            rules=["r"],
            scope={},
            evidence={"lessons": [], "count": 0, "important": False},
        ).id
    htmx = {"HX-Request": "true"}
    scoped = admin_client.client.post(
        f"/personas/{pid}/scope",
        data={"csrf_token": admin_client.csrf, "item": f"best_practice:{practice_id}"},
        headers=htmx,
    )
    assert scoped.status_code == 200 and 'data-testid="persona-scoped-item"' in scoped.text
    unscoped = admin_client.client.post(
        f"/personas/{pid}/scope",
        data={
            "csrf_token": admin_client.csrf,
            "item": f"best_practice:{practice_id}",
            "action": "remove",
        },
        headers=htmx,
    )
    assert "shared by every persona again" in unscoped.text
    made = admin_client.client.post(
        f"/personas/{pid}/default", data={"csrf_token": admin_client.csrf}, headers=htmx
    )
    assert "is now the default persona" in made.text
    refused = admin_client.client.post(
        f"/personas/{pid}/delete", data={"csrf_token": admin_client.csrf}, headers=htmx
    )
    assert "default persona cannot be deleted" in refused.text.lower() or refused.status_code == 200
    admin_client.client.post(
        f"/personas/{DEFAULT_PERSONA_ID}/default",
        data={"csrf_token": admin_client.csrf},
        headers=htmx,
    )
    deleted = admin_client.client.post(
        f"/personas/{pid}/delete", data={"csrf_token": admin_client.csrf}, headers=htmx
    )
    assert "Persona &#39;Swing coach&#39; deleted." in deleted.text


def test_a_persona_with_scoped_knowledge_is_deleted_only_on_an_explicit_choice(
    admin_client: LoggedIn,
) -> None:
    """Review fix: deleting a persona never silently shares the knowledge scoped to it."""
    from app.db.models import BestPractice
    from app.services.learning import best_practices

    pid = _create(admin_client)["id"]
    factory = admin_client.client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        practice = best_practices.create(
            db,
            title="Enter on 5m breakouts",
            body="b",
            rules=["r"],
            scope={},
            evidence={"lessons": [], "count": 0, "important": False},
        )
        practice.persona_scope = pid
        db.commit()
        practice_id = practice.id

    # The list shows the count and the explicit choice.
    page = admin_client.client.get(f"/personas?edit={pid}").text
    assert "1 best practice scoped to it" in page
    assert "Delete and share" in page and 'name="share_scoped"' in page

    refused = admin_client.client.delete(f"/api/personas/{pid}", headers=_headers(admin_client))
    assert refused.status_code == 409
    form = admin_client.client.post(
        f"/personas/{pid}/delete",
        data={"csrf_token": admin_client.csrf},
        headers={"HX-Request": "true"},
    )
    assert "are scoped" in form.text or "is scoped" in form.text
    with factory() as db:
        assert db.get(BestPractice, practice_id).persona_scope == pid

    deleted = admin_client.client.post(
        f"/personas/{pid}/delete",
        data={"csrf_token": admin_client.csrf, "share_scoped": "1"},
        headers={"HX-Request": "true"},
    )
    assert "1 scoped item(s) are now shared by every persona." in deleted.text
    with factory() as db:
        assert db.get(BestPractice, practice_id).persona_scope is None
