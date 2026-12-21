"""The Skills JSON API: login, CSRF, ids that do not belong together, the full lifecycle."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import pytest
from agno.skills.validator import validate_skill_directory
from fastapi import FastAPI
from sqlalchemy.orm import Session, sessionmaker

from app.api.routes.skills import MAX_IMPORT_REQUEST_BYTES
from app.db.models import Proposal, Skill, SkillExample, SkillVersion
from app.services.learning import proposals
from app.services.skills import markdown as md
from app.services.skills import service
from app.services.skills.model import parse_spec
from tests.conftest import LoggedIn
from tests.fixtures.learning_fakes import evidence, make_lesson, make_user
from tests.fixtures.skill_core_fakes import approved_skill, finish_run, spec


def _factory(logged: LoggedIn) -> sessionmaker[Session]:
    app: FastAPI = logged.client.app  # type: ignore[assignment]
    return app.state.session_factory  # type: ignore[no-any-return]


def _post(logged: LoggedIn, path: str, body: dict[str, Any] | None = None) -> Any:
    return logged.client.post(path, json=body or {}, headers={"X-CSRF-Token": logged.csrf})


def _draft(logged: LoggedIn, **overrides: Any) -> SkillVersion:
    with _factory(logged)() as db:
        row = service.create_draft(db, spec(**overrides), user_id=logged.user.id)
        db.expunge(row)
        return row


def _finish(logged: LoggedIn, row: SkillVersion, **kwargs: Any) -> None:
    with _factory(logged)() as db:
        finish_run(db, db.get(SkillVersion, row.id), **kwargs)


def test_routes_need_login(client: Any) -> None:
    for path in ("/api/skills", "/api/skills/abc", "/api/skills/abc/export"):
        assert client.get(path).status_code == 401
    response = client.post("/api/skills/abc/enable", json={})
    assert response.status_code in (401, 403)


@pytest.mark.parametrize(
    "path",
    [
        "/api/skills/{id}/versions/1/approve",
        "/api/skills/{id}/versions/1/reject",
        "/api/skills/{id}/rollback",
        "/api/skills/{id}/enable",
        "/api/skills/{id}/disable",
        "/api/skills/import",
        "/api/learning/proposals/{id}/to-skill",
    ],
)
def test_mutations_need_csrf(admin_client: LoggedIn, path: str) -> None:
    row = _draft(admin_client)
    response = admin_client.client.post(path.format(id=row.skill_id), json={"reason": "x"})
    assert response.status_code == 403
    with _factory(admin_client)() as db:
        assert db.get(SkillVersion, row.id).status == "draft"


def test_full_lifecycle_through_the_api(admin_client: LoggedIn, tmp_path: Path) -> None:
    logged = admin_client
    row = _draft(logged)
    skill_id = row.skill_id

    blocked = _post(logged, f"/api/skills/{skill_id}/versions/1/approve")
    assert blocked.status_code == 409 and "test" in blocked.json()["detail"]

    _finish(logged, row, pass_rate=0.3)
    approved = _post(logged, f"/api/skills/{skill_id}/versions/1/approve", {"reason": "ok"})
    assert approved.status_code == 200, approved.text
    assert approved.json()["latest_test"]["low_pass_rate"] is True

    app: FastAPI = logged.client.app  # type: ignore[assignment]
    folder = app.state.settings.resolved_data_dir / "skills" / "weekly-balance-zones"
    assert validate_skill_directory(folder) == []

    with _factory(logged)() as db:
        v2 = service.new_version(db, skill_id, spec(title="Weekly v2"), user_id=logged.user.id)
        finish_run(db, v2)
    assert _post(logged, f"/api/skills/{skill_id}/versions/2/approve").status_code == 200

    diff = logged.client.get(f"/api/skills/{skill_id}/diff", params={"from": 1, "to": 2})
    assert diff.status_code == 200 and "title" in diff.json()["fields"]

    rolled = _post(logged, f"/api/skills/{skill_id}/rollback", {"version": 1})
    assert rolled.status_code == 200 and rolled.json()["current_version"] == 1
    assert _post(logged, f"/api/skills/{skill_id}/rollback", {"version": "1"}).status_code == 422

    assert _post(logged, f"/api/skills/{skill_id}/disable").json()["active"] is False
    assert _post(logged, f"/api/skills/{skill_id}/enable").json()["active"] is True

    detail = logged.client.get(f"/api/skills/{skill_id}").json()
    assert [v["status"] for v in detail["versions"]] == ["approved", "superseded"]

    with _factory(logged)() as db:
        v3 = service.new_version(db, skill_id, spec(), user_id=logged.user.id)
    no_reason = _post(logged, f"/api/skills/{skill_id}/versions/{v3.version}/reject")
    assert no_reason.status_code == 422
    rejected = _post(
        logged, f"/api/skills/{skill_id}/versions/{v3.version}/reject", {"reason": "loose"}
    )
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"


def test_export_is_a_zip_bundle(admin_client: LoggedIn) -> None:
    row = _draft(admin_client)
    response = admin_client.client.get(f"/api/skills/{row.skill_id}/export")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert 'filename="weekly-balance-zones.zip"' in response.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = archive.namelist()
    assert names == ["weekly-balance-zones/SKILL.md"]
    missing = admin_client.client.get(f"/api/skills/{row.skill_id}/export", params={"version": 9})
    assert missing.status_code == 404


def test_import_as_multipart_and_raw(admin_client: LoggedIn) -> None:
    logged = admin_client
    raw = md.to_zip(md.bundle_files(parse_spec(spec()), 1))
    response = logged.client.post(
        "/api/skills/import",
        files={"file": ("skill.zip", raw, "application/zip")},
        headers={"X-CSRF-Token": logged.csrf},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["version"]["status"] == "draft" and body["version"]["source"] == "import"
    assert body["skill"]["active"] is False
    again = logged.client.post(
        "/api/skills/import",
        content=raw,
        headers={"X-CSRF-Token": logged.csrf, "Content-Type": "application/zip"},
    )
    assert again.status_code == 201 and again.json()["version"]["version"] == 2


def test_import_refuses_scripts_and_oversize(admin_client: LoggedIn) -> None:
    logged = admin_client
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("weekly-balance-zones/SKILL.md", md.render_skill_md(parse_spec(spec())))
        archive.writestr("weekly-balance-zones/scripts/run.py", "print('x')")
    refused = logged.client.post(
        "/api/skills/import",
        content=buffer.getvalue(),
        headers={"X-CSRF-Token": logged.csrf, "Content-Type": "application/zip"},
    )
    assert refused.status_code == 422 and "scripts" in refused.json()["detail"]
    big = logged.client.post(
        "/api/skills/import",
        content=b"0" * (MAX_IMPORT_REQUEST_BYTES + 1),
        headers={"X-CSRF-Token": logged.csrf, "Content-Type": "application/zip"},
    )
    assert big.status_code == 413
    wrong_type = logged.client.post(
        "/api/skills/import",
        content=b"{}",
        headers={"X-CSRF-Token": logged.csrf, "Content-Type": "application/json"},
    )
    assert wrong_type.status_code == 400
    with _factory(logged)() as db:
        assert db.query(Skill).count() == 0


def test_ids_that_do_not_belong_together(admin_client: LoggedIn) -> None:
    logged = admin_client
    first = _draft(logged)
    second = _draft(logged, name="other-skill", title="Other")
    _finish(logged, first)
    # Version 1 exists, but approving it through another skill's id must not
    # touch the first skill: versions are looked up under their own skill.
    with _factory(logged)() as db:
        db.query(SkillVersion).filter_by(id=second.id).delete()
        db.commit()
    crossed = _post(logged, f"/api/skills/{second.skill_id}/versions/1/approve")
    assert crossed.status_code == 404
    with _factory(logged)() as db:
        assert db.get(SkillVersion, first.id).status == "draft"
    for bad in ("../etc", "x" * 65, "a b"):
        assert logged.client.get(f"/api/skills/{bad}").status_code == 404
    assert logged.client.get("/api/skills/unknown-id").status_code == 404
    assert _post(logged, "/api/skills/unknown-id/versions/1/approve").status_code == 404


def test_proposal_to_skill_uses_only_the_users_own_lessons(admin_client: LoggedIn) -> None:
    logged = admin_client
    with _factory(logged)() as db:
        other = make_user(db, "intruder")
        mine = make_lesson(db, logged.user.id, "Mine")
        theirs = make_lesson(db, other, "Theirs")
        created = proposals.create(
            db,
            "skill_draft",
            title="Weekly zones",
            content={
                "name": "weekly-zones",
                "description": "Weekly zones.",
                "steps": ["Find zones."],
                "parameters": {"touches": 3},
                "tools": ["detect_balance_zones"],
            },
            evidence=evidence(mine, theirs),
        )
        proposal_id = created.proposal.id
    response = _post(logged, f"/api/learning/proposals/{proposal_id}/to-skill")
    assert response.status_code == 201, response.text
    version = response.json()["version"]
    assert [e["ref_id"] for e in version["examples"]] == [mine]
    with _factory(logged)() as db:
        assert db.query(SkillExample).filter_by(ref_id=theirs).count() == 0
        assert db.get(Proposal, proposal_id).result_ref["skill_id"] == version["skill_id"]
    again = _post(logged, f"/api/learning/proposals/{proposal_id}/to-skill")
    assert again.status_code == 409
    assert _post(logged, "/api/learning/proposals/missing/to-skill").status_code == 404


def test_approved_skill_listing(admin_client: LoggedIn) -> None:
    with _factory(admin_client)() as db:
        approved_skill(db, admin_client.user.id)
    listed = admin_client.client.get("/api/skills").json()["skills"]
    assert [(s["name"], s["active"], s["current_version"]) for s in listed] == [
        ("weekly-balance-zones", True, 1)
    ]


# Acceptance fix D18: a new version made from an earlier one keeps its examples,
# and a version can be edited in the app (no Export and Import round trip).


def _draft_with_examples(logged: LoggedIn) -> tuple[SkillVersion, list[str]]:
    with _factory(logged)() as db:
        lessons = [make_lesson(db, logged.user.id, f"Lesson {n}") for n in range(3)]
        examples = [{"kind": "lesson", "ref_id": lesson} for lesson in lessons]
        row = service.create_draft(db, spec(examples=examples), user_id=logged.user.id)
        db.expunge(row)
    return row, lessons


def test_reimporting_an_export_keeps_the_examples(admin_client: LoggedIn) -> None:
    logged = admin_client
    row, lessons = _draft_with_examples(logged)
    exported = logged.client.get(f"/api/skills/{row.skill_id}/export").content
    response = logged.client.post(
        "/api/skills/import",
        content=exported,
        headers={"X-CSRF-Token": logged.csrf, "Content-Type": "application/zip"},
    )
    assert response.status_code == 201, response.text
    version = response.json()["version"]
    assert version["version"] == 2
    assert [e["ref_id"] for e in version["examples"]] == lessons


def test_edit_a_version_in_the_app(admin_client: LoggedIn) -> None:
    logged = admin_client
    row, lessons = _draft_with_examples(logged)
    _finish(logged, row)
    assert _post(logged, f"/api/skills/{row.skill_id}/versions/1/approve").status_code == 200
    url = f"/api/skills/{row.skill_id}/versions"
    params = {"balance_min_touches": 2, "balance_min_bars": 6}
    response = _post(logged, url, {"tool_params": params, "change_summary": "Looser touches"})
    assert response.status_code == 201, response.text
    body = response.json()
    version = body["version"]
    assert (version["version"], version["status"], version["source"]) == (2, "draft", "user_edit")
    assert version["tool_params"] == params
    assert version["change_summary"] == "Looser touches"
    assert [e["ref_id"] for e in version["examples"]] == lessons
    # The approved v1 stays current: an edit needs its own test and approval.
    assert body["skill"]["current_version"] == 1
    with _factory(logged)() as db:
        v1 = service.get_version(db, row.skill_id, 1)
        assert v1.tool_params == {"balance_min_touches": 3, "balance_min_bars": 6}
    # Refused: no change, an unknown field, a bad version, a renamed skill, no CSRF.
    same = _post(logged, url, {"tool_params": params, "from_version": 2})
    assert same.status_code == 422 and "nothing changed" in same.json()["detail"]
    assert _post(logged, url, {"triggers": {}}).status_code == 422
    assert _post(logged, url, {"name": "other"}).status_code == 422
    assert _post(logged, url, {"tool_params": {}, "from_version": 9}).status_code == 404
    assert _post(logged, url, {"tool_params": {}, "from_version": "1"}).status_code == 422
    assert _post(logged, "/api/skills/nope/versions", {"tool_params": {}}).status_code == 404
    no_csrf = logged.client.post(url, json={"tool_params": {"balance_min_touches": 4}})
    assert no_csrf.status_code == 403
