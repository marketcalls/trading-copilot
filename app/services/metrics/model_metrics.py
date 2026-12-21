"""Quality per model: a side-by-side comparison table and trend lines.

A model is a (provider, slug) pair as stored on the rows it produced:

* analyses: ``chat_messages.model_provider`` and ``model_slug`` of the
  Analyst's answers only (``chat_messages.agent``), with the review
  counters, edit distance, latency and token usage of each answer. The
  drawings of answers that ended in an error or were stopped count in the
  review counters, exactly as on the dashboard's tiles, so the two views
  agree; the answers themselves, their latency and their tokens do not;
* research answers: the Research agent's answers, counted apart so they
  never dilute the Analyst figures of a model;
* proposals: ``proposals.model_*`` (the Reflection model), for the share of
  its proposals the user approved;
* skill replays: ``skill_versions.model_*`` (the Skill-builder model that
  wrote the version), for the replay pass rate of the versions it wrote.

Cost is left blank (None): the app stores no price list, and ChatGPT plan
models are billed by subscription, so any number would be invented.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any, Final

from sqlalchemy.orm import Session

from app.services.metrics import aggregate as agg
from app.services.metrics import records as rec
from app.services.metrics.buckets import bucket_keys
from app.services.metrics.dashboard import MAX_SERIES, chart
from app.services.metrics.filters import MetricsFilter

COST_NOTE: Final = "Cost is blank: no price list is stored, so no estimate is shown."


def _model_row(
    key: str,
    provider: str | None,
    slug: str | None,
    analyses: Sequence[rec.AnalysisRecord],
    proposals: Sequence[rec.ProposalRecord],
    replays: Sequence[rec.ReplayRecord],
    research: Sequence[rec.AnalysisRecord] = (),
) -> dict[str, Any]:
    reviews = agg.review_totals(analyses)
    edits = agg.edit_distance(analyses)
    outcomes = agg.proposal_outcomes(proposals)
    versions = agg.replay_versions(replays)
    rates = [v["pass_rate"] for s in versions for v in s["versions"] if v["pass_rate"] is not None]
    complete = [a for a in analyses if a.complete]
    latencies = [a.latency_ms for a in complete if a.latency_ms is not None]
    tokens = [a.total_tokens for a in complete if a.total_tokens is not None]
    return {
        "key": key,
        "provider": provider,
        "slug": slug,
        "label": agg.model_label(provider, slug),
        "analyses": reviews["analyses"],
        "research_answers": len(research),
        "proposed": reviews["proposed"],
        "reviewed": reviews["reviewed"],
        "acceptance_rate": reviews["acceptance_rate"],
        "rejection_rate": reviews["rejection_rate"],
        "edit_rate": reviews["edit_rate"],
        "mean_edit_atr": edits["mean_atr"],
        "mean_edit_bars": edits["mean_bars"],
        "avg_latency_ms": agg.mean(latencies),
        "latency_samples": len(latencies),
        "avg_total_tokens": agg.mean(tokens),
        "token_samples": len(tokens),
        "cost": None,
        "proposals_decided": outcomes["decided"],
        "proposal_approval_rate": outcomes["approval_rate"],
        "skill_versions_tested": sum(len(s["versions"]) for s in versions),
        "replay_pass_rate": agg.mean(rates),
    }


def build_from_records(
    f: MetricsFilter,
    analyses: list[rec.AnalysisRecord],
    proposals: list[rec.ProposalRecord],
    replays: list[rec.ReplayRecord],
    research: Sequence[rec.AnalysisRecord] = (),
) -> dict[str, Any]:
    """Per-model rows (most analyses first) and trend charts; pure."""
    names: dict[str, tuple[str | None, str | None]] = {}
    a_by: dict[str, list[rec.AnalysisRecord]] = defaultdict(list)
    q_by: dict[str, list[rec.AnalysisRecord]] = defaultdict(list)
    p_by: dict[str, list[rec.ProposalRecord]] = defaultdict(list)
    r_by: dict[str, list[rec.ReplayRecord]] = defaultdict(list)
    for a in analyses:
        key = agg.model_key(a.provider, a.slug)
        names.setdefault(key, (a.provider, a.slug))
        a_by[key].append(a)
    for q in research:
        key = agg.model_key(q.provider, q.slug)
        names.setdefault(key, (q.provider, q.slug))
        q_by[key].append(q)
    for p in proposals:
        key = agg.model_key(p.provider, p.slug)
        names.setdefault(key, (p.provider, p.slug))
        p_by[key].append(p)
    for r in replays:
        key = agg.model_key(r.provider, r.slug)
        names.setdefault(key, (r.provider, r.slug))
        r_by[key].append(r)

    rows = [
        _model_row(key, provider, slug, a_by[key], p_by[key], r_by[key], q_by[key])
        for key, (provider, slug) in names.items()
    ]
    rows.sort(
        key=lambda r: (
            -r["analyses"],
            -r["research_answers"],
            -r["proposals_decided"],
            r["label"].casefold(),
        )
    )

    # Trend lines for the models with the most analyses, listed by name so a
    # model keeps its colour when a filter changes which others are shown.
    trended = sorted(
        (r for r in rows if r["analyses"] and r["key"]),
        key=lambda r: -r["analyses"],
    )[:MAX_SERIES]
    trended.sort(key=lambda r: r["label"].casefold())
    keys = bucket_keys(f.first, f.last, f.bucket)
    acceptance = []
    counts = []
    for row in trended:
        grouped = agg.group_by_bucket(a_by[row["key"]], lambda a: a.created_at, f.bucket)
        points = agg.series(keys, grouped, agg.review_totals, "acceptance_rate")
        acceptance.append((row["key"], row["label"], [p["value"] for p in points]))
        counts.append(
            (
                row["key"],
                row["label"],
                [sum(1 for a in grouped.get(k, []) if a.complete) for k in keys],
            )
        )
    charts = [
        chart(
            "model_acceptance",
            "Acceptance rate by model",
            "percent",
            keys,
            acceptance,
            description="Share of reviewed agent drawings accepted, per Analyst model.",
        ),
        chart("model_analyses", "Analyses by model", "count", keys, counts),
    ]
    return {
        "filters": f.to_dict(),
        "buckets": keys,
        "empty": not rows,
        "models": rows,
        "charts": charts,
        "notes": [COST_NOTE],
    }


def build_model_metrics(db: Session, f: MetricsFilter) -> dict[str, Any]:
    return build_from_records(
        f,
        # The same records as the dashboard's tiles (errored answers' reviews too).
        rec.load_analyses(db, f, with_unfinished=True),
        rec.load_proposals(db, f),
        rec.load_replays(db, f),
        rec.load_research_answers(db, f),
    )
