"""The Learning page and its partials: login, every tab, escaping, CSP rules, exports.

Rows are written straight into the learning tables (migration 0009) so the
page is tested apart from the Reflection agent. Hostile text sits in every
field a model or the user controls (titles, rules, quotes, rationale,
memory text, run summaries); the page must show it as text only.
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
from app.db.models import (
    BestPractice,
    BestPracticeVersion,
    Lesson,
    LessonAttachment,
    Proposal,
    ReflectionRun,
)
from tests.conftest import LoggedIn, create_admin, login_as
from tests.fixtures.lesson_fakes import add_attachment

HOSTILE = '<script>alert("x")</script><img src=x onerror=alert(1)>'
HOSTILE_ATTR = '" onmouseover="alert(1)'


def _factory(logged: LoggedIn) -> Callable[[], Session]:
    app: FastAPI = logged.client.app  # type: ignore[assignment]
    return app.state.session_factory  # type: ignore[no-any-return]


def _lesson(db: Session, user_id: int, *, title: str, important: bool = False) -> Lesson:
    row = Lesson(
        id=str(uuid.uuid4()),
        user_id=user_id,
        title=title,
        important=important,
        symbol="RELIANCE",
        exchange="NSE",
        timeframe="W",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(row)
    db.commit()
    return row


def _proposal(
    db: Session,
    *,
    kind: str,
    content: dict[str, Any],
    evidence: dict[str, Any],
    title: str = "Weekly balance zones",
    status: str = "pending",
    run_id: str | None = None,
    scope: dict[str, Any] | None = None,
    **extra: Any,
) -> Proposal:
    row = Proposal(
        id=str(uuid.uuid4()),
        kind=kind,
        title=title,
        content=content,
        scope=scope or {"symbols": ["RELIANCE"], "timeframes": ["W"], "task_tags": ["balance"]},
        evidence=evidence,
        rationale=extra.pop("rationale", "Seen in three lessons."),
        confidence=extra.pop("confidence", "high"),
        model_provider="chatgpt",
        model_slug="gpt-test",
        reflection_run_id=run_id,
        status=status,
        fingerprint=uuid.uuid4().hex,
        created_at=utcnow(),
        **extra,
    )
    db.add(row)
    db.commit()
    return row


def _evidence(*lessons: Lesson, quote: str = "three touches on both edges") -> dict[str, Any]:
    items = [{"lesson_id": x.id, "quote": quote, "important": x.important} for x in lessons]
    return {
        "lessons": items,
        "count": len(items),
        "important": any(i["important"] for i in items),
    }


def _best_practice(db: Session, lessons: list[Lesson], image_id: str | None) -> BestPractice:
    bp = BestPractice(
        id=str(uuid.uuid4()),
        title=f"Weekly balance {HOSTILE}",
        current_version=2,
        enabled=True,
        scope={"symbols": ["RELIANCE"], "timeframes": ["W"]},
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(bp)
    db.flush()
    db.add(
        BestPracticeVersion(
            best_practice_id=bp.id,
            version=1,
            body="Mark a balance zone on the weekly chart.",
            rules=["At least 3 touches on both edges"],
            evidence=_evidence(*lessons),
            example_attachment_ids=[],
            created_at=utcnow() - timedelta(days=1),
        )
    )
    db.add(
        BestPracticeVersion(
            best_practice_id=bp.id,
            version=2,
            body="Mark a balance zone on the weekly chart.",
            rules=["At least 3 touches on both edges", f"Ignore wicks {HOSTILE}"],
            evidence=_evidence(*lessons),
            example_attachment_ids=[image_id] if image_id else [],
            created_at=utcnow(),
        )
    )
    db.commit()
    return bp


@pytest.fixture
def seeded(admin_client: LoggedIn) -> dict[str, Any]:
    """Lessons, an image, one proposal of each kind, a decided one, a best practice, a run."""
    with _factory(admin_client)() as db:
        user_id = admin_client.user.id
        lessons = [
            _lesson(db, user_id, title=f"Lesson {n} {HOSTILE}", important=n == 0) for n in range(3)
        ]
        image = add_attachment(db, user_id, None, caption=f"Chart {HOSTILE}")
        db.add(LessonAttachment(lesson_id=lessons[0].id, attachment_id=image.id, caption="Zone"))
        db.commit()
        run = ReflectionRun(
            id=str(uuid.uuid4()),
            trigger="button",
            lesson_ids=[x.id for x in lessons],
            status="complete",
            summary=f"Found one rule. {HOSTILE}",
            model_provider="chatgpt",
            model_slug="gpt-test",
            started_at=utcnow(),
            finished_at=utcnow(),
        )
        db.add(run)
        db.commit()
        evidence = _evidence(*lessons, quote=f"quote {HOSTILE}")
        bp_prop = _proposal(
            db,
            kind="best_practice",
            title=f"Balance {HOSTILE}",
            content={"body": f"Body {HOSTILE}", "rules": [f"Rule {HOSTILE}"]},
            evidence=evidence,
            run_id=run.id,
            rationale=f"Because {HOSTILE}",
        )
        mem_prop = _proposal(
            db,
            kind="memory",
            title=f"EMA {HOSTILE_ATTR}",
            content={"memory": f"Uses 20/50 EMA on daily {HOSTILE}", "topics": ["ema", "daily"]},
            evidence=_evidence(lessons[1]),
            run_id=run.id,
        )
        pref_prop = _proposal(
            db,
            kind="preference",
            title="Pivot strength 3",
            content={"changes": {"balance_min_touches": 4}},
            evidence=_evidence(lessons[2]),
            run_id=run.id,
        )
        skill_prop = _proposal(
            db,
            kind="skill_draft",
            title="Top-down balance check",
            content={
                "name": "weekly-balance",
                "description": f"Find weekly balance {HOSTILE}",
                "steps": ["Load W bars", f"Count touches {HOSTILE}"],
                "parameters": {"min_touches": 3},
                "tools": ["find_balance_zones"],
            },
            evidence=_evidence(lessons[0]),
            run_id=run.id,
        )
        rejected = _proposal(
            db,
            kind="memory",
            title="Rejected one",
            content={"memory": "Likes RSI", "topics": []},
            evidence=_evidence(lessons[1]),
            status="rejected",
            decided_at=utcnow(),
            decision_reason=f"Not true {HOSTILE}",
            run_id=run.id,
        )
        bp = _best_practice(db, lessons, image.id)
        return {
            "lessons": [x.id for x in lessons],
            "image": image.id,
            "run": run.id,
            "bp_prop": bp_prop.id,
            "mem_prop": mem_prop.id,
            "pref_prop": pref_prop.id,
            "skill_prop": skill_prop.id,
            "rejected": rejected.id,
            "bp": bp.id,
        }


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
            # Only our authenticated thumbnails: the hostile <img src=x> stays text.
            assert str(attrs.get("src") or "").startswith("/attachments/"), attrs
    assert "<script>alert" not in html
    assert "<img src=x" not in html


# Login.


@pytest.mark.parametrize(
    "path",
    [
        "/learning",
        "/learning/tabs/proposals",
        "/learning/partials/runs",
        "/learning/partials/proposals/abc",
        "/learning/partials/best-practices/abc",
        "/learning/partials/best-practices/abc/versions",
        "/learning/partials/memories/abc",
        "/learning/best-practices/export.md",
        "/learning/best-practices/abc/export.md",
    ],
)
def test_every_page_needs_login(app: FastAPI, client: TestClient, path: str) -> None:
    with app.state.session_factory() as db:
        create_admin(db, app.state.password_hasher)
    response = client.get(path)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


# Empty states.


@pytest.mark.parametrize(
    ("tab", "marker"),
    [
        ("proposals", 'data-testid="proposals-empty"'),
        ("best-practices", 'data-testid="best-practices-empty"'),
        ("memories", 'data-testid="memories-empty"'),
        ("runs", 'data-testid="runs-empty"'),
    ],
)
def test_empty_tabs(admin_client: LoggedIn, tab: str, marker: str) -> None:
    page = admin_client.client.get(f"/learning?tab={tab}")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert marker in page.text
    assert f'data-testid="learning-panel-{tab}"' in page.text
    _assert_safe(page.text)


def test_page_shell_nav_and_tabs(admin_client: LoggedIn) -> None:
    page = admin_client.client.get("/learning").text
    assert '<a href="/learning" class="nav-link nav-link-active"' in page
    assert 'aria-current="page">Learning</a>' in page
    assert 'role="tablist"' in page
    assert 'id="learning-tab-proposals" role="tab"' in page
    assert 'aria-selected="true"' in page
    assert 'href="/lessons"' in page  # the Lessons tab links to the Phase 6 page
    assert '/static/js/learning/learning.js"' in page
    assert 'type="module"' in page
    assert 'role="tabpanel"' in page
    # The page links the nav from every other page too.
    assert 'href="/learning"' in admin_client.client.get("/lessons").text


def test_unknown_tab_falls_back_and_partial_404(admin_client: LoggedIn) -> None:
    page = admin_client.client.get("/learning?tab=nope")
    assert page.status_code == 200
    assert 'data-testid="learning-panel-proposals"' in page.text
    assert admin_client.client.get("/learning/tabs/nope").status_code == 404
    assert admin_client.client.get("/learning/tabs/lessons").status_code == 404


# Proposals.


def test_proposals_tab_groups_and_escapes(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    page = admin_client.client.get("/learning?tab=proposals").text
    _assert_safe(page)
    assert "&lt;script&gt;alert" in page
    for kind in ("best_practice", "memory", "preference", "skill_draft"):
        assert f'data-proposal-group="{kind}"' in page
    # Groups come in a fixed order: best practices first, skill drafts last.
    assert page.index('data-proposal-group="best_practice"') < page.index(
        'data-proposal-group="skill_draft"'
    )
    assert 'data-testid="learning-tab-count-proposals">4<' in page
    # The decided proposal is in the history with its reason, escaped.
    assert 'data-testid="proposals-decided"' in page
    assert "Not true &lt;script&gt;" in page


def test_proposal_card_parts(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get(f"/learning/partials/proposals/{seeded['bp_prop']}").text
    _assert_safe(html)
    assert 'data-testid="proposal-card"' in html
    assert 'data-action="approve"' in html
    assert "data-edit-form" in html and "data-reject-form" in html
    assert 'name="rules"' in html
    # Scope chips, confidence, model, rationale.
    assert ">RELIANCE<" in html and ">W<" in html and "#balance" in html
    assert "Confidence: high" in html
    assert "chatgpt/gpt-test" in html
    assert "Because &lt;script&gt;" in html
    # Evidence: links to each lesson, the quote, the important marker, a thumbnail.
    for lesson_id in seeded["lessons"]:
        assert f'href="/lessons/{lesson_id}"' in html
    assert "quote &lt;script&gt;" in html
    assert "Includes an important lesson" in html
    assert f'src="/attachments/{seeded["image"]}/thumb"' in html
    assert f'data-lightbox="/attachments/{seeded["image"]}/original"' in html
    assert "Evidence: 3 lessons" in html


def test_edit_form_carries_content_as_json_attribute(
    admin_client: LoggedIn, seeded: dict[str, Any]
) -> None:
    html = admin_client.client.get(f"/learning/partials/proposals/{seeded['mem_prop']}").text
    _assert_safe(html)
    match = re.search(r"data-content='([^']*)'", html)
    assert match, "edit form keeps the original content for the browser"
    # tojson escapes <, > and & so the attribute cannot be closed or a tag opened.
    assert "<" not in match.group(1) and ">" not in match.group(1)
    assert 'name="memory"' in html and 'name="topics"' in html
    assert 'value="ema, daily"' in html
    assert "EMA &#34; onmouseover=" in html or "EMA &quot; onmouseover=" in html


def test_preference_card_shows_old_and_new(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    from app.services.analysis.prefs import AnalysisPrefs

    current = AnalysisPrefs().balance_min_touches
    html = admin_client.client.get(f"/learning/partials/proposals/{seeded['pref_prop']}").text
    assert 'data-testid="preference-diff"' in html
    assert f'<del class="text-red-700 dark:text-red-300">{current}</del>' in html
    assert ">4</ins>" in html
    assert 'name="pref:balance_min_touches"' in html
    assert 'value="4"' in html


def test_skill_draft_is_view_only(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get(f"/learning/partials/proposals/{seeded['skill_prop']}").text
    _assert_safe(html)
    assert 'data-testid="skill-draft-note"' in html
    assert "Phase 8" in html
    assert "data-edit-form" not in html  # no edit then approve
    assert "Keep draft" in html
    assert 'data-action="to-skill"' in html
    assert "data-reject-form" in html
    assert 'data-testid="skill-steps"' in html
    assert "Count touches &lt;script&gt;" in html
    assert "find_balance_zones" in html  # tools and parameters shown under Other fields


def test_decided_card_has_no_actions(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get(f"/learning/partials/proposals/{seeded['rejected']}").text
    assert 'data-testid="proposal-actions"' not in html
    assert 'data-testid="proposal-decision"' in html


@pytest.mark.parametrize("bad", ["nope", "..%2F..%2Fetc", "a b"])
def test_proposal_card_unknown_or_unsafe_id(admin_client: LoggedIn, bad: str) -> None:
    assert admin_client.client.get(f"/learning/partials/proposals/{bad}").status_code == 404


def test_evidence_of_another_users_lesson_is_not_linked(
    admin_client: LoggedIn, make_client: Any
) -> None:
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        other = create_admin(db, app.state.password_hasher, username="second")
        foreign = _lesson(db, other.id, title="Private lesson title")
        image = add_attachment(db, other.id, None)
        db.add(LessonAttachment(lesson_id=foreign.id, attachment_id=image.id))
        db.commit()
        prop = _proposal(
            db, kind="memory", content={"memory": "x y z"}, evidence=_evidence(foreign)
        )
    html = admin_client.client.get(f"/learning/partials/proposals/{prop.id}").text
    assert "Private lesson title" not in html
    assert f'href="/lessons/{foreign.id}"' not in html
    assert f"/attachments/{image.id}/thumb" not in html
    assert "Lesson no longer exists" in html
    # The owner sees it.
    client: TestClient = make_client(app)
    login_as(client, other.id)
    assert "Private lesson title" in client.get(f"/learning/partials/proposals/{prop.id}").text


# Best practices.


def test_best_practices_tab(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    page = admin_client.client.get("/learning?tab=best-practices").text
    _assert_safe(page)
    assert 'data-testid="best-practice-card"' in page
    assert 'data-testid="bp-version">v2<' in page
    assert 'role="switch"' in page and 'aria-checked="true"' in page
    assert f'href="/learning/best-practices/{seeded["bp"]}/export.md"' in page
    assert 'data-testid="bp-export-all"' in page
    assert f'src="/attachments/{seeded["image"]}/thumb"' in page
    assert "Ignore wicks &lt;script&gt;" in page
    assert f'hx-get="/learning/partials/best-practices/{seeded["bp"]}/versions"' in page
    assert "Save as v3" in page


def test_best_practice_versions_diff(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get(
        f"/learning/partials/best-practices/{seeded['bp']}/versions"
    ).text
    _assert_safe(html)
    assert html.index('data-version="2"') < html.index('data-version="1"')
    assert 'data-testid="bp-version-diff"' in html
    assert "+ Rule: Ignore wicks &lt;script&gt;" in html
    assert "Rule: At least 3 touches on both edges" in html


def test_best_practice_card_partial_and_404(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    html = admin_client.client.get(f"/learning/partials/best-practices/{seeded['bp']}").text
    assert f'id="bp-{seeded["bp"]}"' in html
    assert admin_client.client.get("/learning/partials/best-practices/nope").status_code == 404
    assert admin_client.client.get("/learning/best-practices/nope/export.md").status_code == 404


def test_markdown_exports(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    one = admin_client.client.get(f"/learning/best-practices/{seeded['bp']}/export.md")
    assert one.status_code == 200
    assert one.headers["content-type"].startswith("text/markdown")
    disposition = one.headers["content-disposition"]
    assert re.fullmatch(r'attachment; filename="best-practice-[a-z0-9-]+\.md"', disposition)
    assert "<script>" not in one.text  # escaped by the knowledge layer's exporter
    every = admin_client.client.get("/learning/best-practices/export.md")
    assert every.status_code == 200
    assert 'filename="best-practices.md"' in every.headers["content-disposition"]


# Reflection runs.


def test_runs_tab(admin_client: LoggedIn, seeded: dict[str, Any]) -> None:
    page = admin_client.client.get("/learning?tab=runs").text
    _assert_safe(page)
    assert 'id="reflect-start"' in page and "Reflect on recent learnings" in page
    assert 'id="reflect-status"' in page and 'aria-live="polite"' in page
    assert 'data-testid="runs-table"' in page
    assert f'data-run-id="{seeded["run"]}"' in page
    assert "Found one rule. &lt;script&gt;" in page
    assert "5 total, 4 pending, 1 rejected" in page
    history = admin_client.client.get("/learning/partials/runs").text
    assert 'id="runs-history"' in history


def test_running_run_disables_the_button(admin_client: LoggedIn) -> None:
    with _factory(admin_client)() as db:
        db.add(ReflectionRun(id=str(uuid.uuid4()), trigger="chat", status="running"))
        db.commit()
    page = admin_client.client.get("/learning/tabs/runs").text
    assert re.search(r'id="reflect-start"[^>]*disabled', page)


# Memories.


def test_memories_tab_lists_agno_memories(admin_client: LoggedIn) -> None:
    from app.services.learning import memory_store

    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    store = memory_store.memory_store_for(app.state.settings.resolved_data_dir)
    with _factory(admin_client)() as db:
        added = memory_store.add_memory(
            db,
            store,
            f"Uses 20/50 EMA on daily {HOSTILE}",
            ["ema", "daily"],
            {"timeframes": ["D"]},
        )
    page = admin_client.client.get("/learning?tab=memories").text
    _assert_safe(page)
    assert 'data-testid="memory-item"' in page
    assert f'data-memory-id="{added["id"]}"' in page
    assert "Uses 20/50 EMA on daily &lt;script&gt;" in page
    assert ">ema<" in page and ">daily<" in page
    assert 'data-action="delete-memory"' in page
    item = admin_client.client.get(f"/learning/partials/memories/{added['id']}")
    assert item.status_code == 200
    assert "data-memory-edit-form" in item.text
    assert admin_client.client.get("/learning/partials/memories/nope").status_code == 404


def test_memories_tab_survives_a_broken_store(
    admin_client: LoggedIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.learning import memory_store

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(memory_store, "memory_store_for", broken)
    page = admin_client.client.get("/learning?tab=memories")
    assert page.status_code == 200
    assert "The memory store could not be read" in page.text
    assert "database is locked" not in page.text
