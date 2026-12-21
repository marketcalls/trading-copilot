"""Metric record loaders and the full dashboard on hand-built database rows."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from app.db.models import ChatMessage, ReflectionRun
from app.services.metrics import dashboard, model_metrics
from app.services.metrics import records as rec
from app.services.metrics.filters import MetricsFilter, parse_filters
from tests.fixtures import metrics_fakes as mf
from tests.fixtures.metrics_fakes import utc

TODAY = date(2026, 12, 21)
RANGE = {"from": "2026-12-01", "to": "2026-12-10"}


def _f(**extra: str) -> MetricsFilter:
    return parse_filters({**RANGE, **extra}, today=TODAY)


def test_load_analyses_filters_and_skips_non_analyses(db: Session) -> None:
    u = mf.user(db)
    chat = mf.session(db, u.id)
    keep = mf.analysis(
        db,
        chat,
        at=utc(2026, 12, 2),
        metric={
            "proposed": 3,
            "accepted": 1,
            "rejected": 1,
            "edited": 1,
            "edit_distance": {"x": {"edits": 1, "bars": 2, "atr": 0.5}},
        },
        usage={"input_tokens": 10, "output_tokens": 5},
        latency_ms=1200,
    )
    mf.analysis(db, chat, at=utc(2026, 12, 2), status="error")
    mf.analysis(db, chat, at=utc(2026, 12, 2), symbol="TCS", timeframe="W", slug="gpt-z")
    mf.analysis(db, chat, at=utc(2026, 11, 30, 18, 29))  # 23:59 IST on Nov 30: out of range
    reflect = mf.analysis(db, chat, at=utc(2026, 12, 3))
    db.add(ReflectionRun(id="run-1", trigger="chat", status="complete", message_id=reflect.id))
    db.commit()

    rows = rec.load_analyses(db, _f(symbol="reliance"))
    assert [r.id for r in rows] == [keep.id]
    row = rows[0]
    assert (row.proposed, row.accepted, row.rejected, row.edited) == (3, 1, 1, 1)
    assert row.edits == (rec.EditSize(bars=2, atr=0.5),)
    assert row.total_tokens == 15 and row.latency_ms == 1200
    assert len(rec.load_analyses(db, _f())) == 2
    assert len(rec.load_analyses(db, _f(timeframe="W"))) == 1
    assert len(rec.load_analyses(db, _f(model="gpt-z"))) == 1
    assert rec.load_analyses(db, _f(model="chatgpt_plan:gpt-z")) == []


def test_only_analyst_answers_are_analyses_and_research_is_counted_apart(db: Session) -> None:
    """Review fix: Skill-builder, Research and Reflection answers are not analyses."""
    u = mf.user(db)
    chat = mf.session(db, u.id)
    analyst = mf.analysis(db, chat, at=utc(2026, 12, 2), agent="analyst", latency_ms=1000)
    legacy = mf.analysis(db, chat, at=utc(2026, 12, 2))  # before 0011: no agent recorded
    mf.analysis(
        db, chat, at=utc(2026, 12, 2), agent="skill_builder", slug="gpt-builder",
        latency_ms=240_000, usage={"total_tokens": 90_000},
    )  # fmt: skip
    research = mf.analysis(
        db, chat, at=utc(2026, 12, 3), agent="research", slug="gpt-research", latency_ms=5000
    )
    mf.analysis(db, chat, at=utc(2026, 12, 3), agent="reflection")
    db.commit()

    assert {r.id for r in rec.load_analyses(db, _f())} == {analyst.id, legacy.id}
    assert [r.id for r in rec.load_research_answers(db, _f())] == [research.id]
    data = dashboard.build_dashboard(db, _f())
    assert data["reviews"]["analyses"] == 2
    models = {m["key"]: m for m in model_metrics.build_model_metrics(db, _f())["models"]}
    assert "openai_key:gpt-builder" not in models
    assert models["openai_key:gpt-a"]["analyses"] == 2
    assert models["openai_key:gpt-a"]["avg_latency_ms"] == 1000
    assert models["openai_key:gpt-research"]["analyses"] == 0
    assert models["openai_key:gpt-research"]["research_answers"] == 1
    assert models["openai_key:gpt-research"]["avg_latency_ms"] is None


def test_first_minute_of_an_ist_day_is_in_range(db: Session) -> None:
    u = mf.user(db)
    chat = mf.session(db, u.id)
    mf.analysis(db, chat, at=utc(2026, 11, 30, 18, 30))  # 00:00 IST on Dec 1
    mf.analysis(db, chat, at=utc(2026, 12, 10, 18, 29))  # 23:59 IST on Dec 10
    mf.analysis(db, chat, at=utc(2026, 12, 10, 18, 30))  # 00:00 IST on Dec 11
    rows = rec.load_analyses(db, _f())
    assert len(rows) == 2


def test_persona_match_reads_the_column_when_present() -> None:
    # Pure check of the matching rule, independent of migration 0011.
    assert rec.persona_of(SimpleNamespace(persona_id=7)) == "7"
    assert rec.persona_of(SimpleNamespace()) is None
    f = _f(persona="7")
    assert rec._persona_ok(SimpleNamespace(persona_id=7), f)
    assert not rec._persona_ok(SimpleNamespace(persona_id=8), f)
    assert not rec._persona_ok(SimpleNamespace(), f)
    assert rec._persona_ok(SimpleNamespace(), _f())


def test_persona_filter_without_a_persona_column_matches_nothing(db: Session) -> None:
    if hasattr(ChatMessage, "persona_id"):
        pytest.skip("migration 0011 is present; the pure test covers the matching rule")
    u = mf.user(db)
    chat = mf.session(db, u.id)
    mf.analysis(db, chat, at=utc(2026, 12, 2))
    assert rec.load_analyses(db, _f(persona="7")) == []
    assert len(rec.load_analyses(db, _f())) == 1


def test_rejections_take_the_last_reason_of_drawings_still_rejected(db: Session) -> None:
    u = mf.user(db)
    chat = mf.session(db, u.id)
    first = mf.drawing(db, u.id, status="rejected", reasons=["old reason", "Zone  too\nwide"])
    second = mf.drawing(db, u.id, status="rejected", reasons=[None])
    restored = mf.drawing(db, u.id, status="accepted", reasons=["changed my mind"])
    mf.analysis(db, chat, at=utc(2026, 12, 2), annotation_ids=[first.id, second.id, restored.id])
    analyses = rec.load_analyses(db, _f())
    rows = rec.load_rejections(db, analyses)
    reasons = {r.annotation_id: r.reason for r in rows}
    assert reasons == {first.id: "Zone too wide", second.id: None}
    assert rec.load_rejections(db, []) == []


def test_lessons_follow_symbol_and_model_of_their_answer(db: Session) -> None:
    u = mf.user(db)
    chat = mf.session(db, u.id)
    answer = mf.analysis(db, chat, at=utc(2026, 12, 2), slug="gpt-a")
    mf.lesson(db, u.id, at=utc(2026, 12, 2), chat=chat, agent_message=answer)
    mf.lesson(db, u.id, at=utc(2026, 12, 3), chat=chat)  # Teach mode: no agent answer
    mf.lesson(db, u.id, at=utc(2026, 12, 3), chat=chat, symbol="TCS")
    assert len(rec.load_lessons(db, _f())) == 3
    assert len(rec.load_lessons(db, _f(symbol="RELIANCE"))) == 2
    assert len(rec.load_lessons(db, _f(model="gpt-a"))) == 1
    assert rec.load_lessons(db, _f(model="gpt-b")) == []


def test_proposals_by_decision_time_and_scope(db: Session) -> None:
    mf.proposal(db, status="approved", created=utc(2026, 11, 1), decided=utc(2026, 12, 2))
    mf.proposal(db, status="rejected", created=utc(2026, 12, 1), decided=utc(2026, 12, 15))
    mf.proposal(db, status="pending", created=utc(2026, 12, 4))
    mf.proposal(
        db,
        status="edited",
        created=utc(2026, 12, 1),
        decided=utc(2026, 12, 5),
        scope={"symbols": ["TCS"], "timeframes": ["W"]},
        slug="gpt-x",
    )
    rows = rec.load_proposals(db, _f())
    assert sorted(r.status for r in rows) == ["approved", "edited", "pending"]
    # A global scope matches every symbol; a scoped one only its own.
    assert sorted(r.status for r in rec.load_proposals(db, _f(symbol="RELIANCE"))) == [
        "approved",
        "pending",
    ]
    assert [r.status for r in rec.load_proposals(db, _f(model="gpt-x"))] == ["edited"]


def test_replays_by_finish_time_model_and_persona_scope(db: Session) -> None:
    shared = mf.skill(db, "weekly-balance", "Weekly balance")
    scoped = mf.skill(db, "scalper", "Scalper", persona_scope="9")
    v1 = mf.skill_version(db, shared, 1, status="superseded")
    v2 = mf.skill_version(db, shared, 2, status="approved", slug="gpt-c")
    s1 = mf.skill_version(db, scoped, 1)
    mf.replay(db, v1, finished=utc(2026, 12, 2), pass_rate=0.5, passed=2)
    mf.replay(db, v2, finished=utc(2026, 12, 3), pass_rate=0.75, passed=3)
    mf.replay(db, s1, finished=utc(2026, 12, 3), pass_rate=1.0, passed=4)
    mf.replay(db, s1, finished=utc(2026, 12, 3), pass_rate=None, status="running")
    mf.replay(db, v1, finished=utc(2026, 12, 20), pass_rate=0.1)
    assert len(rec.load_replays(db, _f())) == 3
    assert [r.version for r in rec.load_replays(db, _f(model="gpt-c"))] == [2]
    by_persona = rec.load_replays(db, _f(persona="9"))
    assert sorted(r.skill_name for r in by_persona) == [
        "scalper",
        "weekly-balance",
        "weekly-balance",
    ]
    assert {r.skill_name for r in rec.load_replays(db, _f(persona="3"))} == {"weekly-balance"}


def test_full_dashboard_and_models_on_the_database(db: Session) -> None:
    u = mf.user(db)
    chat = mf.session(db, u.id)
    rejected = mf.drawing(db, u.id, status="rejected", reasons=["Too wide"])
    answer = mf.analysis(
        db,
        chat,
        at=utc(2026, 12, 2),
        annotation_ids=[rejected.id],
        metric={"proposed": 2, "accepted": 1, "rejected": 1},
        applied={"best_practices": [{"id": "b"}], "skills": []},
    )
    mf.lesson(db, u.id, at=utc(2026, 12, 2), chat=chat, agent_message=answer)
    f = _f(bucket="week")
    data = dashboard.build_dashboard(db, f)
    assert data["empty"] is False
    assert data["reviews"]["acceptance_rate"] == 0.5
    assert data["rejection_reasons"][0]["reason"] == "Too wide"
    assert data["lessons"]["lessons_per_session"] == 1.0
    assert data["buckets"] == ["2026-11-30", "2026-12-07"]
    models = model_metrics.build_model_metrics(db, f)
    assert [m["key"] for m in models["models"]] == ["openai_key:gpt-a"]
    options = dashboard.filter_options(db)
    assert options["symbols"] == ["RELIANCE"]
    assert options["timeframes"] == ["D"]
    assert options["models"] == [{"value": "openai_key:gpt-a", "label": "gpt-a (openai_key)"}]


def test_empty_database_gives_empty_dashboard(db: Session) -> None:
    data = dashboard.build_dashboard(db, _f())
    assert data["empty"] is True
    assert model_metrics.build_model_metrics(db, _f())["models"] == []
    assert dashboard.filter_options(db)["models"] == []


def test_an_edited_then_rejected_drawing_has_no_edit_distance(db: Session) -> None:
    """Review fix: only drawings that stand edited are measured (no double counting)."""
    from app.db.models import AnnotationEvent
    from app.services.learning import metrics as learning_metrics

    u = mf.user(db)
    chat = mf.session(db, u.id)
    dragged_then_rejected = mf.drawing(db, u.id, status="rejected", reasons=["wrong"])
    accepted = mf.drawing(db, u.id, status="accepted")
    edited = mf.drawing(db, u.id, status="edited")
    deleted = mf.drawing(db, u.id, status="edited")
    deleted.deleted_at = utc(2026, 12, 2)
    for row in (dragged_then_rejected, edited, deleted):
        db.add(
            AnnotationEvent(
                annotation_id=row.id,
                kind="edited",
                actor="human",
                before={"points": [{"time": 1, "price": 100.0}]},
                after={"points": [{"time": 1, "price": 100.0}]},
                diff={"points": [{"delta_time_bars": 12, "atr": 5.0}]},
                created_at=utc(2026, 12, 1),
            )
        )
    answer = mf.analysis(
        db,
        chat,
        at=utc(2026, 12, 2),
        annotation_ids=[dragged_then_rejected.id, accepted.id, edited.id, deleted.id],
    )
    db.commit()
    row = learning_metrics.refresh_turn(db, answer.id)
    assert row is not None
    assert (row.accepted, row.rejected, row.edited) == (1, 1, 1)
    assert set(row.edit_distance or {}) == {edited.id}
    (record,) = rec.load_analyses(db, _f())
    assert len(record.edits) == record.edited == 1


def test_scope_timeframes_are_case_sensitive_and_symbols_are_not() -> None:
    """Review fix: '3m' (3 minutes) never matches a scope of '3M' (3 months)."""
    assert rec._scope_names({"timeframes": ["3M"]}, "timeframes", "3M")
    assert not rec._scope_names({"timeframes": ["3M"]}, "timeframes", "3m")
    assert not rec._scope_names({"timeframes": ["3m"]}, "timeframes", "3M")
    assert rec._scope_names({"timeframes": ["1H"]}, "timeframes", "1h")
    assert rec._scope_names({"symbols": ["reliance"]}, "symbols", "RELIANCE")
    assert rec._scope_names({"timeframes": []}, "timeframes", "3m")


# Acceptance fix D6: reviews of drawings proposed by an answer that then
# ended in an error still count; the answer is not an analysis.


def test_reviews_of_an_errored_answers_drawings_count_on_the_dashboard(db: Session) -> None:
    u = mf.user(db)
    chat = mf.session(db, u.id)
    mf.analysis(db, chat, at=utc(2026, 12, 2), metric={"proposed": 4, "accepted": 1, "rejected": 3})
    # ICICIBANK in the acceptance run: draw_annotations ran, then the plan limit hit.
    mf.analysis(
        db, chat, at=utc(2026, 12, 2, 13), status="error", metric={"proposed": 3, "accepted": 3}
    )
    # An errored answer that proposed nothing is still not counted at all.
    mf.analysis(db, chat, at=utc(2026, 12, 2, 14), status="error", metric={"proposed": 0})

    # Other callers (model metrics) keep complete answers only.
    assert len(rec.load_analyses(db, _f())) == 1
    data = dashboard.build_dashboard(db, _f())
    reviews = data["reviews"]
    assert reviews["analyses"] == 1
    assert (reviews["proposed"], reviews["accepted"], reviews["rejected"]) == (7, 4, 3)
    assert reviews["unfinished_proposed"] == 3
    tile = next(t for t in data["tiles"] if t["key"] == "analyses")
    assert tile["value"] == 1 and "3 drawings from answers that ended in an error" in tile["detail"]
    assert data["applied"]["analyses"] == 1


def test_model_metrics_count_the_same_reviews_as_the_tiles(db: Session) -> None:
    """Acceptance fix D16: the per-model row agrees with the dashboard's tiles."""
    u = mf.user(db)
    chat = mf.session(db, u.id)
    mf.analysis(
        db, chat, at=utc(2026, 12, 2), metric={"proposed": 4, "accepted": 1, "rejected": 3},
        latency_ms=1000, usage={"total_tokens": 100},
    )  # fmt: skip
    mf.analysis(
        db, chat, at=utc(2026, 12, 2, 13), status="error", metric={"proposed": 3, "accepted": 3},
        latency_ms=9000, usage={"total_tokens": 900},
    )  # fmt: skip
    reviews = dashboard.build_dashboard(db, _f())["reviews"]
    (row,) = model_metrics.build_model_metrics(db, _f())["models"]
    assert row["reviewed"] == reviews["reviewed"]
    assert row["acceptance_rate"] == reviews["acceptance_rate"]
    assert row["reviewed"] == 7 and row["analyses"] == 1
    # Latency and tokens stay those of complete answers.
    assert row["avg_latency_ms"] == 1000 and row["avg_total_tokens"] == 100
    counts = next(c for c in model_metrics.build_model_metrics(db, _f())["charts"]
                  if c["id"] == "model_analyses")  # fmt: skip
    assert sum(v for s in counts["series"] for v in s["values"] if v) == 1


# Acceptance fix D7: before and after an approval inside one day.


def test_hour_buckets_and_the_knowledge_filter_split_before_and_after(db: Session) -> None:
    u = mf.user(db)
    chat = mf.session(db, u.id)
    bp = {"id": "bp-1", "version": 1, "title": "Weekly balance zones", "label": "[B1]"}
    # 03:00 and 03:20 IST before the approval, 04:10 IST after (one IST day).
    mf.analysis(
        db, chat, at=utc(2026, 12, 2, 21, 30), metric={"proposed": 8, "accepted": 1, "rejected": 7}
    )
    mf.analysis(
        db, chat, at=utc(2026, 12, 2, 21, 50), metric={"proposed": 5, "rejected": 4, "edited": 1}
    )
    mf.analysis(
        db,
        chat,
        at=utc(2026, 12, 2, 22, 40),
        applied={"memories": [], "best_practices": [bp], "skills": []},
        metric={"proposed": 5, "accepted": 5},
    )
    day = {"from": "2026-12-03", "to": "2026-12-03"}
    after = dashboard.build_dashboard(
        db, parse_filters({**day, "knowledge": "best_practice:bp-1:1"}, today=TODAY)
    )
    assert after["reviews"]["acceptance_rate"] == 1.0
    assert after["reviews"]["analyses"] == 1
    before = dashboard.build_dashboard(
        db,
        parse_filters(
            {**day, "knowledge": "best_practice:bp-1", "applied": "without"}, today=TODAY
        ),
    )
    assert before["reviews"]["accepted"] == 1 and before["reviews"]["reviewed"] == 13
    # A different version of the best practice is not the one approved.
    other = dashboard.build_dashboard(
        db, parse_filters({**day, "knowledge": "best_practice:bp-1:2"}, today=TODAY)
    )
    assert other["reviews"]["analyses"] == 0
    hourly = dashboard.build_dashboard(db, parse_filters({**day, "bucket": "hour"}, today=TODAY))
    assert len(hourly["buckets"]) == 24 and hourly["buckets"][3] == "2026-12-03T03:00"
    reviews_chart = next(c for c in hourly["charts"] if c["id"] == "reviews")
    accepted = reviews_chart["series"][0]["values"]
    assert accepted[3] == round(1 / 13, 4) and accepted[4] == 1.0
    options = dashboard.filter_options(db)["knowledge"]
    assert options == [
        {
            "value": "best_practice:bp-1",
            "label": "Best practice 'Weekly balance zones' (any version)",
        },
        {"value": "best_practice:bp-1:1", "label": "Best practice 'Weekly balance zones' v1"},
    ]
    # Acceptance fix D22: the version-less filter in force is an option, so it shows selected.
    anyv = parse_filters({**day, "knowledge": "best_practice:bp-1"}, today=TODAY)
    assert "best_practice:bp-1" in [
        o["value"] for o in dashboard.filter_options(db, anyv)["knowledge"]
    ]
    typed = parse_filters({**day, "knowledge": "memory:m-9"}, today=TODAY)
    assert dashboard.filter_options(db, typed)["knowledge"][0] == {
        "value": "memory:m-9",
        "label": "memory:m-9 (from the address)",
    }
