"""The Skills library and skill detail pages: login, rendering, escaping, CSP rules.

Rows are written straight into the skill tables (migration 0010) so the pages
are tested apart from the Skill-builder and the replay engine. Hostile text
sits in every field a model or the user controls (titles, descriptions,
steps, parameters, triggers, change summaries, reject reasons, replay
reasons, captions, builder summaries); the pages must show it as text only.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import timedelta
from html.parser import HTMLParser
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import Lesson, Proposal
from app.db.models.skill import Skill, SkillBuilderRun, SkillExample, SkillTestRun, SkillVersion
from tests.conftest import LoggedIn, create_admin
from tests.fixtures.lesson_fakes import add_attachment

HOSTILE = '<script>alert("x")</script><img src=x onerror=alert(1)>'
HOSTILE_ATTR = "' onmouseover='alert(1)"


def _factory(logged: LoggedIn) -> Callable[[], Session]:
    app: FastAPI = logged.client.app  # type: ignore[assignment]
    return app.state.session_factory  # type: ignore[no-any-return]


class _TagAudit(HTMLParser):
    """Collects what a browser would see as tags and attributes (not text)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.script_text: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        self._in_script = tag == "script"

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script and data.strip():
            self.script_text.append(data)


def _assert_safe(html: str) -> None:
    """No hostile markup survived: no injected tag, handler, inline script or style."""
    audit = _TagAudit()
    audit.feed(html)
    assert not audit.script_text, "inline script code"
    for tag, attrs in audit.tags:
        names = set(attrs)
        assert not any(n.startswith("on") for n in names), (tag, attrs)
        assert "style" not in names, (tag, attrs)
        if tag == "script":
            assert attrs.get("src"), (tag, attrs)
        if tag == "img":
            assert str(attrs.get("src") or "").startswith("/attachments/"), attrs
    assert "<script>alert" not in html
    assert "<img src=x" not in html


def _lesson(db: Session, user_id: int, title: str) -> Lesson:
    row = Lesson(
        id=str(uuid.uuid4()),
        user_id=user_id,
        title=title,
        symbol="RELIANCE",
        exchange="NSE",
        timeframe="W",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(row)
    db.commit()
    return row


def _version(db: Session, skill: Skill, version: int, status: str, **extra: Any) -> SkillVersion:
    row = SkillVersion(
        skill_id=skill.id,
        version=version,
        status=status,
        title=extra.pop("title", skill.title),
        description=extra.pop("description", "Mark weekly balance zones."),
        triggers=extra.pop(
            "triggers",
            {"symbols": ["RELIANCE"], "timeframes": ["W"], "task_tags": ["balance_zone"]},
        ),
        steps=extra.pop("steps", ["Load weekly bars", "Find balance zones"]),
        tool_params=extra.pop("tool_params", {"balance_min_bars": 6, "balance_min_touches": 3}),
        body_markdown=extra.pop("body_markdown", "# Weekly balance zones\n\n1. Load bars"),
        source=extra.pop("source", "agent"),
        model_provider="chatgpt",
        model_slug="gpt-test",
        created_at=utcnow() - timedelta(days=10 - version),
        **extra,
    )
    db.add(row)
    db.commit()
    return row


def _result(lesson: Lesson, status: str, score: float | None, reason: str) -> dict[str, Any]:
    return {
        "lesson_id": lesson.id,
        "title": lesson.title,
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "timeframe": "W",
        "status": status,
        "passed": status == "passed",
        "score": score,
        "reason": reason,
        "details": [
            {
                "kind": "zone",
                "side": "demand",
                "outcome": "accepted",
                "passed": status == "passed",
                "score": score,
                "reason": f"edge off {HOSTILE}",
                "closest": {
                    "score": score,
                    "matched": status == "passed",
                    "components": [
                        {
                            "name": "upper",
                            "distance": 0.31,
                            "unit": "atr",
                            "tolerance": 0.5,
                            "credit": 1.0,
                            "passed": True,
                        },
                        {
                            "name": "start",
                            "distance": 3,
                            "unit": "bars",
                            "tolerance": 2,
                            "credit": 0.5,
                            "passed": False,
                        },
                    ],
                },
            }
        ]
        if status != "skipped"
        else [],
    }


def _run(
    db: Session, version: SkillVersion, rate: float | None, prev: float | None, results: list[Any]
) -> SkillTestRun:
    row = SkillTestRun(
        id=str(uuid.uuid4()),
        skill_version_id=version.id,
        status="finished",
        lessons_total=5,
        lessons_matched=4,
        lessons_passed=1,
        lessons_skipped=1,
        pass_rate=rate,
        previous_pass_rate=prev,
        tolerance={"price_atr": 0.5, "time_bars": 2},
        results=results,
        started_at=utcnow(),
        finished_at=utcnow(),
    )
    db.add(row)
    db.commit()
    return row


@pytest.fixture
def seeded(admin_client: LoggedIn) -> dict[str, Any]:
    with _factory(admin_client)() as db:
        user_id = admin_client.user.id
        lessons = [_lesson(db, user_id, f"Lesson {n} {HOSTILE}") for n in range(4)]
        image = add_attachment(db, user_id, None, caption=f"Chart {HOSTILE}")
        build = SkillBuilderRun(
            id=str(uuid.uuid4()),
            trigger="button",
            status="complete",
            summary=f"Drafted one skill. {HOSTILE}",
            model_provider="chatgpt",
            model_slug="gpt-test",
            started_at=utcnow(),
            finished_at=utcnow(),
        )
        db.add(build)
        db.commit()

        skill = Skill(
            id=str(uuid.uuid4()),
            name="weekly-balance-zones",
            title=f"Weekly balance {HOSTILE}",
            enabled=True,
            current_version=2,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(skill)
        db.commit()
        v1 = _version(db, skill, 1, "superseded", decided_at=utcnow())
        v2 = _version(
            db,
            skill,
            2,
            "approved",
            decided_at=utcnow(),
            tool_params={"balance_min_bars": 8, "balance_min_touches": 3},
        )
        v3 = _version(
            db,
            skill,
            3,
            "draft",
            description=f"Better zones {HOSTILE}",
            steps=[f"Count touches {HOSTILE}", "Find balance zones"],
            tool_params={"balance_min_bars": 8, "balance_min_touches": 4, "note": HOSTILE_ATTR},
            triggers={"symbols": ["RELIANCE"], "timeframes": ["W", "D"], "phrases": [HOSTILE]},
            change_summary=f"Raised touches {HOSTILE}",
            body_markdown=f"# Notes\n\n{HOSTILE}",
            builder_run_id=build.id,
        )
        db.add_all(
            [
                SkillExample(skill_version_id=v3.id, kind="lesson", ref_id=lessons[0].id),
                SkillExample(
                    skill_version_id=v3.id,
                    kind="attachment",
                    ref_id=image.id,
                    caption=f"Example {HOSTILE}",
                ),
                SkillExample(skill_version_id=v3.id, kind="chart_snapshot", ref_id=lessons[1].id),
                SkillExample(skill_version_id=v3.id, kind="lesson", ref_id=str(uuid.uuid4())),
            ]
        )
        db.commit()
        _run(db, v2, 0.75, 0.5, [_result(lessons[0], "passed", 1.0, "every drawing matched")])
        _run(
            db,
            v3,
            0.4,
            0.75,
            [
                _result(lessons[0], "passed", 1.0, "every drawing matched"),
                _result(lessons[1], "failed", 0.5, f"1 of 1 drawings did not match {HOSTILE}"),
                _result(lessons[2], "failed", 0.0, "no candidate"),
                _result(lessons[3], "skipped", None, f"bars are not cached {HOSTILE}"),
            ],
        )

        other = Skill(
            id=str(uuid.uuid4()),
            name="daily-swings",
            title="Daily swings",
            enabled=False,
            current_version=None,
            persona_scope="swing-trader",
            created_at=utcnow(),
            updated_at=utcnow() - timedelta(days=1),
        )
        db.add(other)
        db.commit()
        _version(db, other, 1, "draft", triggers={"timeframes": ["D"], "task_tags": ["swing"]})
        return {
            "skill": skill.id,
            "other": other.id,
            "lessons": [x.id for x in lessons],
            "image": image.id,
            "v1": v1.id,
            "build": build.id,
        }


# Login.


@pytest.mark.parametrize(
    "path",
    [
        "/skills",
        "/skills/abc",
        "/skills/partials/card/abc",
        "/skills/partials/detail/abc",
        "/skills/partials/builder-runs",
        "/skills/partials/library",
    ],
)
def test_every_page_needs_login(app: FastAPI, client: TestClient, path: str) -> None:
    with app.state.session_factory() as db:
        create_admin(db, app.state.password_hasher)
    response = client.get(path)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


# Library.


def test_empty_library(admin_client: LoggedIn) -> None:
    response = admin_client.client.get("/skills")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    html = response.text
    _assert_safe(html)
    assert 'data-testid="skills-empty"' in html
    assert "No skills yet" in html
    assert 'id="build-start"' in html
    assert "data-import-form" in html
    assert "No builder runs yet." in html
    assert 'href="/skills" class="nav-link nav-link-active"' in html
    assert '/static/js/skills/library.js"' in html


def test_library_lists_skills_escaped(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get("/skills").text
    _assert_safe(html)
    assert html.count('data-testid="skill-card"') == 2
    assert "Weekly balance &lt;script&gt;" in html
    assert "Current v2" in html
    assert "Waiting for review: v3" in html
    # The last finished replay is the newest version's (v3, 40%), flagged low.
    assert '<span class="badge-warning" data-testid="pass-rate">40%</span>' in html
    assert "Symbols: RELIANCE" not in html  # chips, not the summary text
    assert 'title="Timeframe">W</span>' in html
    # The other skill: disabled, never approved, scoped to a persona, not tested.
    card = html[html.index(f'id="skill-{seeded["other"]}"') :]
    assert "No approved version" in card
    assert 'aria-checked="false"' in card
    assert "swing-trader" in card
    assert "Not tested" in card
    # Recent builder runs show the model's summary as text.
    assert "Drafted one skill. &lt;script&gt;" in html


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("status=enabled", {"skill"}),
        ("status=disabled", {"other"}),
        ("status=review", {"skill", "other"}),
        ("status=unapproved", {"other"}),
        # Filters look at the version shown on the card (the current one, else the newest).
        ("timeframe=D", {"other"}),
        ("timeframe=W", {"skill"}),
        ("tag=swing", {"other"}),
        ("q=daily", {"other"}),
        ("q=nothing-matches", set()),
    ],
)
def test_library_filters(
    admin_client: LoggedIn, seeded: dict[str, Any], query: str, expected: set[str]
) -> None:
    html = admin_client.client.get(f"/skills?{query}").text
    shown = {key for key in ("skill", "other") if f'id="skill-{seeded[key]}"' in html}
    assert shown == expected
    if not expected:
        assert "No skill matches these filters." in html


def test_library_filter_choices(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get("/skills").text
    assert '<option value="D" >D</option>' in html or '<option value="D">D</option>' in html
    assert ">swing</option>" in html


def test_card_partial(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    response = admin_client.client.get(f"/skills/partials/card/{seeded['skill']}")
    assert response.status_code == 200
    _assert_safe(response.text)
    assert response.text.lstrip().startswith("<article")
    assert f'data-skill-id="{seeded["skill"]}"' in response.text
    assert admin_client.client.get("/skills/partials/card/nope").status_code == 404
    assert admin_client.client.get("/skills/partials/card/a.b").status_code == 404


def test_builder_runs_partial(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get("/skills/partials/builder-runs").text
    _assert_safe(html)
    assert f'data-builder-run="{seeded["build"]}"' in html
    assert "gpt-test" in html


def test_builder_run_summaries_show_without_markdown_markers(
    admin_client: LoggedIn, seeded: dict[str, Any]
) -> None:
    """Acceptance fix D20: the model's Markdown does not show as literal asterisks."""
    from app.db.models import SkillBuilderRun

    factory = admin_client.client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as db:
        run = db.get(SkillBuilderRun, seeded["build"])
        run.summary = "**NSE weekly balance zones on closes (v1)**\n* `balance_min_touches` 3"
        db.commit()
    html = admin_client.client.get("/skills/partials/builder-runs").text
    assert "NSE weekly balance zones on closes (v1)" in html
    assert "**" not in html and "`" not in html
    assert "- balance_min_touches 3" in html


def test_library_partial_lists_the_skills_with_the_page_filters(
    admin_client: LoggedIn, seeded: dict[str, Any]
) -> None:
    """Acceptance fix D17: the list a build refreshes, with its count."""
    response = admin_client.client.get("/skills/partials/library")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    html = response.text
    _assert_safe(html)
    assert html.lstrip().startswith("<section") and 'id="skill-library"' in html
    assert f'data-skill-id="{seeded["skill"]}"' in html
    assert 'data-testid="skill-count"' in html and "skills-empty" not in html
    filtered = admin_client.client.get("/skills/partials/library?q=no-such-skill-anywhere").text
    assert "No skill matches these filters." in filtered
    page = admin_client.client.get("/skills").text
    assert page.count(' id="skill-library"') == 1
    assert page.count('data-testid="skill-count"') == 1


def test_library_when_tables_are_missing(
    admin_client: LoggedIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import skills_views

    def broken(*_: Any, **__: Any) -> Any:
        raise skills_views.SkillsUnavailableError("no such table: skills")

    monkeypatch.setattr(skills_views, "library", broken)
    response = admin_client.client.get("/skills")
    assert response.status_code == 200
    assert 'data-testid="skills-unavailable"' in response.text
    assert "no such table" not in response.text  # the database error stays in the log


# Detail.


def test_detail_renders_versions_escaped(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    response = admin_client.client.get(f"/skills/{seeded['skill']}")
    assert response.status_code == 200
    html = response.text
    _assert_safe(html)
    assert '/static/js/skills/detail.js"' in html
    assert '/static/js/chat/lightbox.js"' in html
    assert html.count('data-testid="skill-version"') == 3
    # Newest first; v2 is current.
    assert (
        html.index('id="version-3"') < html.index('id="version-2"') < html.index('id="version-1"')
    )
    v2 = html[html.index('id="version-2"') : html.index('id="version-1"')]
    assert 'data-testid="is-current"' in v2
    assert "Better zones &lt;script&gt;" in html
    assert "Count touches &lt;script&gt;" in html
    assert "Raised touches &lt;script&gt;" in html
    assert "balance_min_touches" in html
    assert 'title="Phrase">"&lt;script&gt;' in html
    assert f'href="/api/skills/{seeded["skill"]}/export"' in html


def test_detail_diff_data_cannot_break_out(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get(f"/skills/{seeded['skill']}").text
    match = re.search(r"data-versions='([^']*)'", html)
    assert match, "the diff data is embedded for the browser"
    data = match.group(1)
    assert "<" not in data and ">" not in data and "'" not in data
    assert "\\u003cscript\\u003e" in data
    # Default comparison: the newest version against the current one.
    assert '<option value="2" selected>' in html
    assert '<option value="3" selected>' in html
    assert 'data-testid="diff-output"' in html


def test_detail_compare_query(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get(f"/skills/{seeded['skill']}?from=1&to=2").text
    assert '<option value="1" selected>' in html
    assert '<option value="2" selected>' in html
    # Unknown versions fall back to the default.
    html = admin_client.client.get(f"/skills/{seeded['skill']}?from=9&to=1").text
    assert html.count(" selected>") == 2
    assert '<option value="1" selected>' in html


def test_detail_test_runs_and_results(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get(f"/skills/{seeded['skill']}").text
    v3 = html[html.index('id="version-3"') : html.index('id="version-2"')]
    assert "Pass rate 40%" in v3
    assert "previous version 75%" in v3
    assert "(-35 points)" in v3
    assert "0.5 ATR on price" in v3 and "2 bars on time" in v3
    for outcome in ("passed", "partial", "failed", "skipped"):
        assert f'data-result-outcome="{outcome}"' in v3, outcome
    assert "bars are not cached &lt;script&gt;" in v3
    assert "1 of 1 drawings did not match &lt;script&gt;" in v3
    assert "upper 0.31 ATR (within 0.5: yes)" in v3
    assert "start 3 bars (within 2: no)" in v3
    assert "Demand zone" in v3
    assert f'href="/lessons/{seeded["lessons"][1]}"' in v3
    assert "Results: 1 passed, 1 partial, 1 failed, 1 skipped." in v3


def test_detail_examples(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get(f"/skills/{seeded['skill']}").text
    assert f'src="/attachments/{seeded["image"]}/thumb"' in html
    assert f'data-lightbox="/attachments/{seeded["image"]}/original"' in html
    assert 'data-lightbox-caption="Example &lt;script&gt;' in html
    assert 'data-example-kind="chart_snapshot"' in html
    assert "Lesson no longer exists" in html


def test_detail_actions(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get(f"/skills/{seeded['skill']}").text
    v3 = html[html.index('id="version-3"') : html.index('id="version-2"')]
    v2 = html[html.index('id="version-2"') : html.index('id="version-1"')]
    v1 = html[html.index('id="version-1"') :]
    # The draft: test, approve (with the low pass-rate warning), reject.
    assert 'data-action="test"' in v3
    assert 'data-testid="approve-pass-rate">40%' in v3
    assert 'data-testid="approve-low-warning"' in v3
    assert "below 60%" in v3
    assert 'data-action="approve" data-version="3">' in v3  # enabled
    assert "data-reject-form" in v3
    # The current version cannot be rolled back to; the superseded one can.
    assert 'data-action="rollback"' not in v2
    assert "data-approve-details" not in v2
    assert 'data-action="rollback" data-version="1"' in v1
    assert 'role="switch"' in html


def test_approve_needs_a_finished_test(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get(f"/skills/{seeded['other']}").text
    _assert_safe(html)
    assert 'data-testid="approve-no-test"' in html
    assert 'data-action="approve" data-version="1" disabled aria-disabled="true"' in html
    assert 'data-testid="diff-single"' in html
    assert "None approved yet" in html


def test_detail_partial(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    response = admin_client.client.get(f"/skills/partials/detail/{seeded['skill']}?from=1&to=3")
    assert response.status_code == 200
    _assert_safe(response.text)
    assert response.text.lstrip().startswith('<div id="skill-detail"')
    assert '<option value="1" selected>' in response.text
    assert admin_client.client.get("/skills/partials/detail/nope").status_code == 404


def test_missing_skill(admin_client: LoggedIn) -> None:
    response = admin_client.client.get("/skills/does-not-exist")
    assert response.status_code == 404
    assert 'data-testid="skill-missing"' in response.text
    assert "detail.js" not in response.text
    assert admin_client.client.get("/skills/bad.id").status_code == 404


def test_running_replay_marks_the_body(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    with _factory(admin_client)() as db:
        version = db.query(SkillVersion).filter_by(skill_id=seeded["other"]).one()
        db.add(
            SkillTestRun(
                id=str(uuid.uuid4()),
                skill_version_id=version.id,
                status="running",
                started_at=utcnow(),
            )
        )
        db.commit()
    html = admin_client.client.get(f"/skills/{seeded['other']}").text
    assert 'data-test-running="1"' in html
    assert "Replay running" in html
    # A running replay is not a finished test: approval still waits.
    assert 'data-testid="approve-no-test"' in html


# Learning page hook.


def test_rejected_skill_draft_has_no_turn_into_skill(admin_client: LoggedIn) -> None:
    with _factory(admin_client)() as db:
        rows = []
        for status in ("pending", "rejected"):
            row = Proposal(
                id=str(uuid.uuid4()),
                kind="skill_draft",
                title="Weekly zones",
                content={"name": "weekly-zones", "steps": [{"text": "Load bars"}]},
                scope={},
                evidence={"lessons": [], "count": 0},
                status=status,
                fingerprint=uuid.uuid4().hex,
                created_at=utcnow(),
            )
            db.add(row)
            rows.append(row)
        db.commit()
        ids = [r.id for r in rows]
    pending = admin_client.client.get(f"/learning/partials/proposals/{ids[0]}").text
    rejected = admin_client.client.get(f"/learning/partials/proposals/{ids[1]}").text
    assert f'data-action="to-skill" data-proposal-id="{ids[0]}"' in pending
    assert 'data-action="to-skill"' not in rejected


# End to end through the Skills API (the core services write the rows).


def test_proposal_to_skill_then_test_and_approve(admin_client: LoggedIn) -> None:
    client = admin_client.client
    headers = {"X-CSRF-Token": admin_client.csrf}
    with _factory(admin_client)() as db:
        proposal = Proposal(
            id=str(uuid.uuid4()),
            kind="skill_draft",
            title=f"Weekly zones {HOSTILE}",
            content={
                "name": "weekly-zones",
                "description": f"Mark weekly zones {HOSTILE}",
                "steps": ["Load weekly bars", f"Find zones {HOSTILE}"],
                "parameters": {"balance_min_touches": 4},
            },
            scope={"timeframes": ["W"]},
            evidence={"lessons": [], "count": 0},
            status="pending",
            fingerprint=uuid.uuid4().hex,
            created_at=utcnow(),
        )
        db.add(proposal)
        db.commit()
        proposal_id = proposal.id

    made = client.post(f"/api/learning/proposals/{proposal_id}/to-skill", json={}, headers=headers)
    assert made.status_code == 201, made.text
    skill_id = made.json()["skill"]["id"]

    card = client.get(f"/learning/partials/proposals/{proposal_id}").text
    _assert_safe(card)
    assert f'href="/skills/{skill_id}"' in card
    assert 'data-action="to-skill"' not in card

    library = client.get("/skills").text
    _assert_safe(library)
    assert f'id="skill-{skill_id}"' in library
    assert "Waiting for review: v1" in library

    detail = client.get(f"/skills/{skill_id}").text
    _assert_safe(detail)
    assert 'data-testid="approve-no-test"' in detail
    assert "Find zones &lt;script&gt;" in detail

    tested = client.post(f"/api/skills/{skill_id}/versions/1/test", json={}, headers=headers)
    assert tested.status_code == 200, tested.text
    detail = client.get(f"/skills/{skill_id}").text
    _assert_safe(detail)
    assert 'data-testid="test-run"' in detail
    assert 'data-testid="approve-no-test"' not in detail
    assert 'data-testid="approve-no-lessons"' in detail  # no lesson matched the triggers

    approved = client.post(f"/api/skills/{skill_id}/versions/1/approve", json={}, headers=headers)
    assert approved.status_code == 200, approved.text
    detail = client.get(f"/skills/{skill_id}").text
    assert 'data-testid="is-current"' in detail
    assert "v1</dd>" in detail


# Review fixes: approve panel denominators, baseline label, stale runs, diff data, header.


def _other_version(admin_client: LoggedIn, seeded: dict[str, Any]) -> SkillVersion:
    with _factory(admin_client)() as db:
        return db.query(SkillVersion).filter_by(skill_id=seeded["other"]).one()


def _finished(
    admin_client: LoggedIn,
    version_id: int,
    *,
    matched: int,
    skipped: int,
    passed: int,
    rate: float | None,
    baseline: dict[str, Any] | None = None,
    previous: float | None = None,
) -> None:
    with _factory(admin_client)() as db:
        db.add(
            SkillTestRun(
                id=str(uuid.uuid4()),
                skill_version_id=version_id,
                status="finished",
                lessons_total=matched,
                lessons_matched=matched,
                lessons_passed=passed,
                lessons_skipped=skipped,
                pass_rate=rate,
                previous_pass_rate=previous,
                tolerance={"price_atr": 0.5, "time_bars": 2, "baseline": baseline},
                results=[],
                started_at=utcnow(),
                finished_at=utcnow(),
            )
        )
        db.commit()


def test_approve_warns_when_every_matching_lesson_was_skipped(
    admin_client: LoggedIn, seeded: dict[str, Any]
) -> None:
    version = _other_version(admin_client, seeded)
    _finished(admin_client, version.id, matched=3, skipped=3, passed=0, rate=None)
    html = admin_client.client.get(f"/skills/{seeded['other']}").text
    assert 'data-testid="approve-no-lessons"' in html
    assert "No lesson could be checked: 3 skipped because their bars are not cached" in html
    assert "0 passed of 0 evaluated lessons, 3 skipped" in html
    # The badge warns too (a null rate vouches for nothing).
    assert 'class="badge-warning" data-testid="pass-rate"' in html


def test_approve_counts_use_the_pass_rate_denominator(
    admin_client: LoggedIn, seeded: dict[str, Any]
) -> None:
    version = _other_version(admin_client, seeded)
    _finished(admin_client, version.id, matched=3, skipped=2, passed=1, rate=1.0)
    html = admin_client.client.get(f"/skills/{seeded['other']}").text
    assert "1 passed of 1 evaluated lesson, 2 skipped" in html
    assert 'data-testid="approve-no-lessons"' not in html


def test_approve_panel_names_the_baseline(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    version = _other_version(admin_client, seeded)
    baseline = {"version": 2, "role": "current", "pass_rate": 1.0,
                "tolerance": {"price_atr": 0.5, "time_bars": 2}}  # fmt: skip
    _finished(
        admin_client, version.id, matched=4, skipped=0, passed=2, rate=0.5,
        baseline=baseline, previous=1.0,
    )  # fmt: skip
    html = admin_client.client.get(f"/skills/{seeded['other']}").text
    assert "against v2, the current version: 100%" in html
    assert 'data-testid="approve-worse-warning"' in html
    assert "replays worse than v2, the current version" in html


def test_a_stale_running_replay_does_not_block_the_test_button(
    admin_client: LoggedIn, seeded: dict[str, Any]
) -> None:
    version = _other_version(admin_client, seeded)
    with _factory(admin_client)() as db:
        db.add(
            SkillTestRun(
                id=str(uuid.uuid4()),
                skill_version_id=version.id,
                status="running",
                started_at=utcnow() - timedelta(hours=2),
            )
        )
        db.commit()
    html = admin_client.client.get(f"/skills/{seeded['other']}").text
    assert 'data-test-running="1"' not in html
    assert "Test (replay on past lessons)" in html


def test_startup_sweeps_interrupted_test_runs(
    admin_client: LoggedIn, seeded: dict[str, Any]
) -> None:
    import asyncio

    from app.api.routes import skills_build

    version = _other_version(admin_client, seeded)
    with _factory(admin_client)() as db:
        db.add(
            SkillTestRun(
                id="left-running", skill_version_id=version.id, status="running",
                started_at=utcnow(),
            )
        )  # fmt: skip
        db.commit()
    asyncio.run(skills_build.on_startup(admin_client.client.app))  # type: ignore[arg-type]
    with _factory(admin_client)() as db:
        row = db.get(SkillTestRun, "left-running")
        assert row is not None and row.status == "error" and row.finished_at is not None


def test_diff_data_carries_examples_and_tools(
    admin_client: LoggedIn, seeded: dict[str, Any]
) -> None:
    import html as html_mod
    import json

    with _factory(admin_client)() as db:
        v3 = db.query(SkillVersion).filter_by(skill_id=seeded["skill"], version=3).one()
        v3.allowed_tools = ["detect_balance_zones"]
        db.commit()
    page = admin_client.client.get(f"/skills/{seeded['skill']}").text
    raw = re.search(r"data-versions='([^']*)'", page)
    assert raw is not None
    versions = {v["version"]: v for v in json.loads(html_mod.unescape(raw.group(1)))}
    assert versions[3]["allowed_tools"] == ["detect_balance_zones"]
    kinds = [(e["kind"], e["ref_id"]) for e in versions[3]["examples"]]
    assert ("lesson", seeded["lessons"][0]) in kinds
    assert ("attachment", seeded["image"]) in kinds
    assert versions[2]["examples"] == [] and versions[2]["allowed_tools"] == []


def test_the_heading_is_part_of_the_re_rendered_body(
    admin_client: LoggedIn, seeded: dict[str, Any]
) -> None:
    partial = admin_client.client.get(f"/skills/partials/detail/{seeded['skill']}").text
    assert 'data-testid="skill-title"' in partial
    assert "data-skill-title=" in partial
    page = admin_client.client.get(f"/skills/{seeded['skill']}").text
    # Exactly one heading: the one inside #skill-detail.
    assert page.count('data-testid="skill-title"') == 1
    _assert_safe(page)


def test_detail_offers_an_edit_as_a_new_version(
    admin_client: LoggedIn, seeded: dict[str, Any]
) -> None:
    """Acceptance fix D18: a version is edited in the app, its parameters prefilled as JSON."""
    html = admin_client.client.get(f"/skills/{seeded['skill']}").text
    _assert_safe(html)
    assert html.count("data-edit-form") >= 2
    form = html.split('data-edit-form data-version="3"', 1)[1].split("</form>", 1)[0]
    assert 'name="tool_params"' in form and 'name="change_summary"' in form
    assert "&#34;balance_min_touches&#34;: 4" in form
    # The hostile parameter value stays text inside the textarea.
    assert HOSTILE_ATTR not in form
