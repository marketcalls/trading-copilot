"""Pure aggregations of the Learning dashboard on hand-built records."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from app.services.metrics import aggregate as agg
from app.services.metrics import dashboard, model_metrics
from app.services.metrics.filters import parse_filters
from app.services.metrics.records import (
    AnalysisRecord,
    EditSize,
    LessonRecord,
    ProposalRecord,
    RejectionRecord,
    ReplayRecord,
    edit_sizes,
    normalise_reason,
    total_tokens,
)

TODAY = date(2026, 12, 21)


def at(day: int, hour: int = 6, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def a(
    day: int = 1, *, hour: int = 6, session: str = "s1", slug: str | None = "gpt-a", **kw: Any
) -> AnalysisRecord:
    return AnalysisRecord(
        id=f"m{day}{hour}{session}{slug}{len(kw)}",
        session_id=session,
        created_at=at(day, hour),
        provider="openai_key" if slug else None,
        slug=slug,
        **kw,
    )


def test_rate_and_mean_are_none_without_data() -> None:
    assert agg.ratio(1, 0) is None
    assert agg.ratio(2, 3) == 0.6667
    assert agg.mean([]) is None
    assert agg.mean([None, 1, 2]) == 1.5


def test_review_totals_use_reviewed_drawings_only() -> None:
    rows = [
        a(proposed=4, accepted=2, rejected=1, edited=0),
        a(2, proposed=3, accepted=1, rejected=0, edited=1),
    ]
    out = agg.review_totals(rows)
    assert out["proposed"] == 7 and out["reviewed"] == 5
    assert out["acceptance_rate"] == 0.6
    assert out["rejection_rate"] == 0.2
    assert out["edit_rate"] == 0.2
    empty = agg.review_totals([a(proposed=3)])
    assert empty["acceptance_rate"] is None and empty["reviewed"] == 0


def test_edit_distance_in_atr_and_bars() -> None:
    rows = [
        a(edits=(EditSize(bars=2, atr=0.5), EditSize(bars=4, atr=None))),
        a(2, edits=(EditSize(bars=0, atr=1.5),)),
    ]
    out = agg.edit_distance(rows)
    assert out == {"edited_drawings": 3, "mean_bars": 2.0, "mean_atr": 1.0, "atr_samples": 2}
    assert agg.edit_distance([a()])["mean_atr"] is None


def test_edit_sizes_read_turn_metrics_json() -> None:
    sizes = edit_sizes(
        {
            "b": {"edits": 2, "bars": -3, "pct": 1.2, "atr": 0.75},
            "a": {"edits": 1, "bars": True, "atr": "x"},
            "c": "junk",
        }
    )
    assert sizes == (EditSize(bars=0, atr=None), EditSize(bars=3, atr=0.75))
    assert edit_sizes(None) == ()


def test_total_tokens_prefers_total_then_sums_parts() -> None:
    assert total_tokens({"total_tokens": 900, "input_tokens": 1}) == 900
    assert total_tokens({"input_tokens": 300, "output_tokens": 50}) == 350
    assert total_tokens({"input_tokens": True}) is None
    assert total_tokens(None) is None


def test_applied_counts_per_analysis() -> None:
    applied = {
        "memories": [{"id": "m", "cited": True}],
        "best_practices": [{"id": "b1", "cited": True}, {"id": "b2", "cited": False}],
        "skills": [{"id": "s", "followed": True, "cited": True}],
    }
    out = agg.applied_counts([a(applied=applied), a(2, applied={})])
    assert out["best_practices_per_analysis"] == 1.0
    assert out["skills_per_analysis"] == 0.5
    assert out["skills_followed_per_analysis"] == 0.5
    assert out["memories_per_analysis"] == 0.5
    assert out["cited_rate"] == 0.75
    assert agg.applied_counts([])["skills_per_analysis"] is None


def test_lessons_per_session_counts_active_sessions() -> None:
    lessons = [
        LessonRecord("l1", "s1", at(1)),
        LessonRecord("l2", "s1", at(1)),
        LessonRecord("l3", "s3", at(1)),
        LessonRecord("l4", None, at(1)),
    ]
    out = agg.lessons_per_session(lessons, [a(session="s1"), a(session="s2")])
    assert out == {"lessons": 4, "sessions": 3, "lessons_per_session": 1.3333}
    assert agg.lessons_per_session([], [])["lessons_per_session"] is None


def test_rejection_reasons_group_case_insensitively() -> None:
    rows = [
        RejectionRecord("x1", "m", "Zone too wide", at(1)),
        RejectionRecord("x2", "m", "zone too wide", at(1)),
        RejectionRecord("x3", "m", None, at(1)),
        RejectionRecord("x4", "m", "Wrong swing", at(1)),
    ]
    out = agg.rejection_reasons(rows)
    assert out[0] == {"reason": "Zone too wide", "count": 2, "share": 0.5, "given": True}
    assert [r["reason"] for r in out[1:]] == ["No reason given", "Wrong swing"]
    assert out[1]["given"] is False
    assert agg.rejection_reasons([]) == []


def test_normalise_reason() -> None:
    assert normalise_reason("  two\n\nlines  ") == "two lines"
    assert normalise_reason("   ") is None
    long = normalise_reason("x" * 500)
    assert long is not None and len(long) == 160 and long.endswith("...")


def p(status: str, kind: str = "memory", edit: float | None = None) -> ProposalRecord:
    return ProposalRecord(
        id=f"{status}{kind}{edit}",
        kind=kind,
        status=status,
        created_at=at(1),
        decided_at=None if status == "pending" else at(2),
        provider="openai_key",
        slug="gpt-r",
        edit_distance=edit,
    )


def test_proposal_outcomes() -> None:
    rows = [
        p("approved"),
        p("edited", edit=0.2),
        p("edited", "best_practice", 0.4),
        p("rejected"),
        p("pending"),
    ]
    out = agg.proposal_outcomes(rows)
    assert (out["approved"], out["edited"], out["rejected"], out["pending"]) == (1, 2, 1, 1)
    assert out["approved_total"] == 3 and out["decided"] == 4
    assert out["approval_rate"] == 0.75
    assert out["mean_edit_distance"] == 0.3
    assert out["by_kind"] == {
        "best_practice": {"edited": 1},
        "memory": {"approved": 1, "edited": 1, "rejected": 1, "pending": 1},
    }
    assert agg.proposal_outcomes([])["approval_rate"] is None


def r(
    version: int, rate: float | None, day: int, *, run: str = "", skill: str = "k1"
) -> ReplayRecord:
    return ReplayRecord(
        run_id=f"{skill}-{version}-{day}{run}",
        skill_id=skill,
        skill_name=skill,
        skill_title=f"Skill {skill}",
        version=version,
        version_status="testing",
        provider="openai_key",
        slug="gpt-b",
        pass_rate=rate,
        lessons_matched=4,
        lessons_passed=round((rate or 0) * 4),
        finished_at=at(day),
    )


def test_replay_pass_rates_over_versions_use_the_latest_run() -> None:
    rows = [r(1, 0.25, 1), r(1, 0.5, 3), r(2, None, 4), r(3, 0.75, 5), r(1, 1.0, 2, skill="k0")]
    out = agg.replay_versions(rows)
    assert [s["skill_id"] for s in out] == ["k0", "k1"]
    versions = out[1]["versions"]
    assert [v["version"] for v in versions] == [1, 2, 3]
    assert versions[0]["pass_rate"] == 0.5 and versions[0]["runs"] == 2
    assert versions[1]["change"] is None
    # v3 compares with the last known rate (v1), skipping v2 with no match.
    assert versions[2]["change"] == 0.25
    assert versions[0]["model"] == "gpt-b (openai_key)"


def test_series_marks_empty_buckets_as_gaps() -> None:
    grouped = agg.group_by_bucket(
        [a(1, accepted=1, rejected=1), a(3, accepted=2)], lambda x: x.created_at, "day"
    )
    keys = ["2026-12-01", "2026-12-02", "2026-12-03"]
    points = agg.series(keys, grouped, agg.review_totals, "acceptance_rate", ["reviewed"])
    assert points == [
        {"bucket": "2026-12-01", "value": 0.5, "reviewed": 2},
        {"bucket": "2026-12-02", "value": None, "reviewed": 0},
        {"bucket": "2026-12-03", "value": 1.0, "reviewed": 2},
    ]


def test_group_by_bucket_in_ist_across_midnight() -> None:
    late = a(1, hour=18, accepted=1)  # 23:30 IST on the 1st
    later = AnalysisRecord(
        id="x", session_id="s", created_at=datetime(2026, 12, 1, 18, 30, tzinfo=UTC), rejected=1
    )
    grouped = agg.group_by_bucket([late, later], lambda x: x.created_at, "day")
    assert {k: len(v) for k, v in grouped.items()} == {"2026-12-01": 1, "2026-12-02": 1}


def test_dashboard_from_records_is_empty_without_data() -> None:
    f = parse_filters({"from": "2026-12-01", "to": "2026-12-03"}, today=TODAY)
    out = dashboard.build_from_records(f, [], [], [], [], [])
    assert out["empty"] is True
    assert out["buckets"] == ["2026-12-01", "2026-12-02", "2026-12-03"]
    assert all(c["empty"] for c in out["charts"])
    tiles = {t["key"]: t["value"] for t in out["tiles"]}
    assert tiles["analyses"] == 0
    # No reviews means no rate: never a made-up 0%.
    assert tiles["acceptance_rate"] is None and tiles["mean_atr"] is None
    assert out["rejection_reasons"] == [] and out["replays"] == []


def test_dashboard_from_records_charts_and_tiles() -> None:
    f = parse_filters({"from": "2026-12-01", "to": "2026-12-02"}, today=TODAY)
    analyses = [
        a(1, proposed=2, accepted=1, rejected=1, edits=(EditSize(3, 0.6),)),
        a(2, session="s2", proposed=1, edited=1, applied={"skills": [{"id": "s"}]}),
    ]
    lessons = [LessonRecord("l1", "s2", at(2))]
    proposals = [p("approved"), p("rejected")]
    replays = [r(1, 0.5, 1), r(2, 0.75, 2)]
    out = dashboard.build_from_records(f, analyses, [], lessons, proposals, replays)
    charts = {c["id"]: c for c in out["charts"]}
    reviews = {s["key"]: s["values"] for s in charts["reviews"]["series"]}
    assert reviews == {"acceptance_rate": [0.5, 0.0], "rejection_rate": [0.5, 0.0]}
    assert charts["edit_atr"]["series"][0]["values"] == [0.6, None]
    # Day 1 had an active session and no lesson: a real 0, not a gap.
    assert charts["lessons"]["series"][0]["values"] == [0.0, 1.0]
    # Both proposals were decided on the 2nd.
    proposals_chart = {s["key"]: s["values"] for s in charts["proposals"]["series"]}
    assert proposals_chart == {"approved": [0, 1], "rejected": [0, 1]}
    assert charts["replay_pass_rate"]["x"] == ["v1", "v2"]
    assert charts["replay_pass_rate"]["x_kind"] == "category"
    assert charts["replay_pass_rate"]["series"][0]["values"] == [0.5, 0.75]
    assert charts["applied"]["series"][1]["values"] == [0.0, 1.0]
    tiles = {t["key"]: t for t in out["tiles"]}
    assert tiles["acceptance_rate"]["value"] == round(1 / 3, 4)
    assert tiles["acceptance_rate"]["detail"] == "1 of 3 reviewed"
    assert out["empty"] is False


def test_chart_of_zero_counts_is_empty() -> None:
    spec = dashboard.chart("c", "t", "count", ["a", "b"], [("k", "K", [0, 0])])
    assert spec["empty"] is True
    assert dashboard.chart("c", "t", "percent", ["a"], [("k", "K", [0.0])])["empty"] is False


def test_per_model_comparison() -> None:
    f = parse_filters({"from": "2026-12-01", "to": "2026-12-02"}, today=TODAY)
    analyses = [
        a(1, slug="gpt-a", accepted=3, rejected=1, latency_ms=1000, total_tokens=500),
        a(1, hour=7, slug="gpt-a", latency_ms=3000, edits=(EditSize(2, 0.4),)),
        a(2, slug="gpt-z", accepted=0, rejected=2),
        a(2, slug=None),
    ]
    proposals = [p("approved"), p("rejected"), p("pending")]
    replays = [r(1, 0.5, 1), r(2, 1.0, 2)]
    out = model_metrics.build_from_records(f, analyses, proposals, replays)
    rows = {m["key"]: m for m in out["models"]}
    # Most analyses first, then most decided proposals, then by name.
    assert list(rows) == [
        "openai_key:gpt-a",
        "openai_key:gpt-z",
        "",
        "openai_key:gpt-r",
        "openai_key:gpt-b",
    ]
    gpt_a = rows["openai_key:gpt-a"]
    assert gpt_a["analyses"] == 2 and gpt_a["acceptance_rate"] == 0.75
    assert gpt_a["avg_latency_ms"] == 2000.0 and gpt_a["latency_samples"] == 2
    assert gpt_a["avg_total_tokens"] == 500.0 and gpt_a["token_samples"] == 1
    assert gpt_a["mean_edit_atr"] == 0.4 and gpt_a["mean_edit_bars"] == 2.0
    assert gpt_a["cost"] is None
    assert rows["openai_key:gpt-z"]["rejection_rate"] == 1.0
    assert rows[""]["label"] == "Not recorded"
    assert rows["openai_key:gpt-r"]["proposal_approval_rate"] == 0.5
    builder = rows["openai_key:gpt-b"]
    assert builder["replay_pass_rate"] == 0.75 and builder["skill_versions_tested"] == 2
    assert builder["analyses"] == 0 and builder["acceptance_rate"] is None
    charts = {c["id"]: c for c in out["charts"]}
    # Trend lines only for recorded models with analyses, listed by name.
    assert [s["key"] for s in charts["model_acceptance"]["series"]] == [
        "openai_key:gpt-a",
        "openai_key:gpt-z",
    ]
    assert charts["model_analyses"]["series"][0]["values"] == [2, 0]
    assert model_metrics.build_from_records(f, [], [], [])["empty"] is True
