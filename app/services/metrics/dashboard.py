"""The Learning dashboard: tiles, trend charts and tables from stored data.

``build_dashboard`` loads the filtered records once and returns one JSON
safe dict that both the page (server-rendered tiles and tables) and the
JSON API (and through it the browser charts) use, so the two never
disagree. Every number is computed from stored rows (``records.py``); a
period with no data shows a gap or an empty state, never a made-up zero
rate.

Chart specs are plain data: ``{id, title, unit, x_kind, x, series: [{key,
label, values}], empty}`` with one value per x key (None for a gap). Units
are fixed per chart so a chart never needs two axes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import models as orm
from app.db.models import ChatMessage, Lesson, Proposal, SkillVersion
from app.services.metrics import aggregate as agg
from app.services.metrics import records as rec
from app.services.metrics.buckets import bucket_keys
from app.services.metrics.filters import MetricsFilter

# Charts with one line per entity show at most this many (the rest are in
# the tables), so colours stay distinguishable.
MAX_SERIES: Final = 6
MAX_OPTIONS: Final = 200

NOTES: Final[dict[str, str]] = {
    "persona_proposals": "Proposals have no persona, so the persona filter does not apply to them.",
    "persona_missing": (
        "This database has no persona column on answers yet, so a persona filter matches nothing."
    ),
}


def chart(
    chart_id: str,
    title: str,
    unit: str,
    x: Sequence[str],
    series: Sequence[tuple[str, str, Sequence[float | int | None]]],
    *,
    x_kind: str = "date",
    description: str = "",
) -> dict[str, Any]:
    """A chart spec. ``empty`` is true when no series has a single known value."""
    items = [{"key": key, "label": label, "values": list(values)} for key, label, values in series]
    empty = not any(v is not None for item in items for v in item["values"])
    # A count series of all zeros is "nothing happened": also empty.
    if not empty and unit == "count":
        empty = not any(v for item in items for v in item["values"])
    return {
        "id": chart_id,
        "title": title,
        "description": description,
        "unit": unit,
        "x_kind": x_kind,
        "x": list(x),
        "series": items,
        "empty": empty,
    }


def _values(points: Sequence[Mapping[str, Any]]) -> list[Any]:
    return [p["value"] for p in points]


def _per_bucket(
    keys: Sequence[str],
    grouped: Mapping[str, Sequence[Any]],
    compute: Callable[[Sequence[Any]], dict[str, Any]],
    value: str,
) -> list[Any]:
    return _values(agg.series(keys, grouped, compute, value))


def _tile(key: str, label: str, value: Any, unit: str, detail: str = "") -> dict[str, Any]:
    return {"key": key, "label": label, "value": value, "unit": unit, "detail": detail}


def _tiles(
    reviews: Mapping[str, Any],
    edits: Mapping[str, Any],
    lessons: Mapping[str, Any],
    proposals: Mapping[str, Any],
    applied: Mapping[str, Any],
) -> list[dict[str, Any]]:
    return [
        _tile(
            "analyses",
            "Analyses",
            reviews["analyses"],
            "count",
            (
                f"plus {reviews['unfinished_proposed']} drawings from answers that ended "
                "in an error"
                if reviews.get("unfinished_proposed")
                else ""
            ),
        ),
        _tile(
            "acceptance_rate",
            "Drawings accepted",
            reviews["acceptance_rate"],
            "percent",
            f"{reviews['accepted']} of {reviews['reviewed']} reviewed",
        ),
        _tile(
            "rejection_rate",
            "Drawings rejected",
            reviews["rejection_rate"],
            "percent",
            f"{reviews['rejected']} of {reviews['reviewed']} reviewed",
        ),
        _tile(
            "mean_atr",
            "Mean edit (ATR)",
            edits["mean_atr"],
            "atr",
            f"{edits['atr_samples']} edited drawings with an ATR",
        ),
        _tile(
            "mean_bars",
            "Mean edit (bars)",
            edits["mean_bars"],
            "bars",
            f"{edits['edited_drawings']} edited drawings",
        ),
        _tile(
            "lessons_per_session",
            "Lessons per session",
            lessons["lessons_per_session"],
            "decimal",
            f"{lessons['lessons']} lessons in {lessons['sessions']} sessions",
        ),
        _tile(
            "approval_rate",
            "Proposals approved",
            proposals["approval_rate"],
            "percent",
            f"{proposals['approved_total']} of {proposals['decided']} decided, "
            f"{proposals['pending']} pending",
        ),
        _tile(
            "best_practices_per_analysis",
            "Best practices per analysis",
            applied["best_practices_per_analysis"],
            "decimal",
            f"{applied['best_practices_total']} applied in total",
        ),
        _tile(
            "skills_per_analysis",
            "Skills per analysis",
            applied["skills_per_analysis"],
            "decimal",
            f"{applied['skills_total']} applied, {applied['skills_followed_total']} followed",
        ),
    ]


def _replay_chart(replays: list[dict[str, Any]]) -> dict[str, Any]:
    shown = replays[:MAX_SERIES]
    versions = sorted({v["version"] for s in shown for v in s["versions"]})
    x = [f"v{n}" for n in versions]
    series = []
    for skill in shown:
        by_version = {v["version"]: v["pass_rate"] for v in skill["versions"]}
        series.append((skill["skill_id"], skill["title"], [by_version.get(n) for n in versions]))
    return chart(
        "replay_pass_rate",
        "Skill replay pass rate by version",
        "percent",
        x,
        series,
        x_kind="category",
        description="Latest finished replay of each version.",
    )


def _notes(f: MetricsFilter) -> list[str]:
    out: list[str] = []
    if f.persona is not None:
        out.append(NOTES["persona_proposals"])
        if not hasattr(ChatMessage, "persona_id"):
            out.append(NOTES["persona_missing"])
    return out


def build_from_records(
    f: MetricsFilter,
    analyses: list[rec.AnalysisRecord],
    rejections: list[rec.RejectionRecord],
    lessons: list[rec.LessonRecord],
    proposals: list[rec.ProposalRecord],
    replays: list[rec.ReplayRecord],
) -> dict[str, Any]:
    """The dashboard from already loaded records (pure, so it is tested without a DB)."""
    keys = bucket_keys(f.first, f.last, f.bucket)
    by_analysis = agg.group_by_bucket(analyses, lambda a: a.created_at, f.bucket)
    by_lesson = agg.group_by_bucket(lessons, lambda r: r.created_at, f.bucket)
    decided = [p for p in proposals if p.status != "pending"]
    by_proposal = agg.group_by_bucket(decided, lambda p: p.decided_at, f.bucket)

    reviews = agg.review_totals(analyses)
    edits = agg.edit_distance(analyses)
    applied = agg.applied_counts(analyses)
    lesson_stats = agg.lessons_per_session(lessons, analyses)
    outcomes = agg.proposal_outcomes(proposals)
    replay_table = agg.replay_versions(replays)

    lessons_series = [
        agg.lessons_per_session(by_lesson.get(k, []), by_analysis.get(k, []))["lessons_per_session"]
        for k in keys
    ]
    charts = [
        chart(
            "reviews",
            "Agent drawings accepted and rejected",
            "percent",
            keys,
            [
                (
                    "acceptance_rate",
                    "Accepted",
                    _per_bucket(keys, by_analysis, agg.review_totals, "acceptance_rate"),
                ),
                (
                    "rejection_rate",
                    "Rejected",
                    _per_bucket(keys, by_analysis, agg.review_totals, "rejection_rate"),
                ),
            ],
            description="Share of reviewed agent drawings, by the period the analysis ran.",
        ),
        chart(
            "edit_atr",
            "Edit distance in ATR",
            "atr",
            keys,
            [
                (
                    "mean_atr",
                    "Mean ATR",
                    _per_bucket(keys, by_analysis, agg.edit_distance, "mean_atr"),
                )
            ],
            description=(
                "Net price move from the proposed to the final drawing, largest anchor"
                " point, in ATR multiples at proposal time."
            ),
        ),
        chart(
            "edit_bars",
            "Edit distance in bars",
            "bars",
            keys,
            [
                (
                    "mean_bars",
                    "Mean bars",
                    _per_bucket(keys, by_analysis, agg.edit_distance, "mean_bars"),
                )
            ],
            description=(
                "Net bars moved from the proposed to the final drawing, largest anchor point."
            ),
        ),
        chart(
            "lessons",
            "Lessons per session",
            "decimal",
            keys,
            [("lessons_per_session", "Lessons per session", lessons_series)],
        ),
        chart(
            "proposals",
            "Proposals decided",
            "count",
            keys,
            [
                (
                    "approved",
                    "Approved",
                    _per_bucket(keys, by_proposal, agg.proposal_outcomes, "approved_total"),
                ),
                (
                    "rejected",
                    "Rejected",
                    _per_bucket(keys, by_proposal, agg.proposal_outcomes, "rejected"),
                ),
            ],
        ),
        chart(
            "applied",
            "Best practices and skills applied per analysis",
            "decimal",
            keys,
            [
                (
                    "best_practices",
                    "Best practices",
                    _per_bucket(
                        keys, by_analysis, agg.applied_counts, "best_practices_per_analysis"
                    ),
                ),
                (
                    "skills",
                    "Skills",
                    _per_bucket(keys, by_analysis, agg.applied_counts, "skills_per_analysis"),
                ),
            ],
        ),
        _replay_chart(replay_table),
    ]
    empty = not (analyses or lessons or proposals or replays)
    return {
        "filters": f.to_dict(),
        "buckets": keys,
        "empty": empty,
        "tiles": _tiles(reviews, edits, lesson_stats, outcomes, applied),
        "reviews": reviews,
        "edit_distance": edits,
        "applied": applied,
        "lessons": lesson_stats,
        "proposals": outcomes,
        "rejection_reasons": agg.rejection_reasons(rejections),
        "replays": replay_table,
        "charts": charts,
        "notes": _notes(f),
    }


def build_dashboard(db: Session, f: MetricsFilter) -> dict[str, Any]:
    analyses = rec.load_analyses(db, f, with_unfinished=True)
    return build_from_records(
        f,
        analyses,
        rec.load_rejections(db, analyses),
        rec.load_lessons(db, f),
        rec.load_proposals(db, f),
        rec.load_replays(db, f),
    )


# ----------------------------------------------------------------- filter options


def _distinct(db: Session, column: Any, *where: Any) -> list[str]:
    stmt = select(column).where(column.is_not(None), *where).distinct().limit(MAX_OPTIONS)
    return sorted({str(v) for v in db.scalars(stmt) if v})


def _personas(db: Session) -> list[dict[str, str]]:
    # The personas table arrives with migration 0011; until then there is
    # nothing to pick.
    persona = getattr(orm, "Persona", None)
    if persona is None:
        return []
    try:
        rows = db.scalars(select(persona).limit(MAX_OPTIONS)).all()
    except Exception:
        db.rollback()
        return []
    out = [{"id": str(r.id), "name": str(getattr(r, "name", r.id))} for r in rows]
    return sorted(out, key=lambda p: p["name"].casefold())


def filter_options(db: Session, selected: MetricsFilter | None = None) -> dict[str, Any]:
    """The values the filter form offers: only ones that occur in stored data.

    ``selected`` is the filter in force: a knowledge filter it applies is
    always offered (and so shown as selected), even when it was typed into
    the URL in a spelling the stored answers do not list.
    """
    assistant = ChatMessage.role == "assistant"
    symbols = set(_distinct(db, ChatMessage.chart_symbol, assistant)) | set(
        _distinct(db, Lesson.symbol)
    )
    timeframes = set(_distinct(db, ChatMessage.chart_timeframe, assistant)) | set(
        _distinct(db, Lesson.timeframe)
    )
    pairs: set[tuple[str | None, str]] = set()
    for model_cls in (ChatMessage, Proposal, SkillVersion):
        stmt = (
            select(model_cls.model_provider, model_cls.model_slug)
            .where(model_cls.model_slug.is_not(None))
            .distinct()
            .limit(MAX_OPTIONS)
        )
        pairs.update((p, s) for p, s in db.execute(stmt) if s)
    models = sorted(
        ({"value": agg.model_key(p, s), "label": agg.model_label(p, s)} for p, s in pairs),
        key=lambda m: m["label"].casefold(),
    )
    return {
        "symbols": sorted(symbols)[:MAX_OPTIONS],
        "timeframes": sorted(timeframes)[:MAX_OPTIONS],
        "models": models[:MAX_OPTIONS],
        "personas": _personas(db),
        "knowledge": _knowledge_options(
            db, selected.knowledge.value if selected and selected.knowledge else None
        ),
    }


# Answers scanned for the knowledge filter's options (newest first).
KNOWLEDGE_SCAN: Final = 2000


def _knowledge_options(db: Session, selected: str | None = None) -> list[dict[str, str]]:
    """Best practices (per version and any version) and memories some answer had applied.

    Only items that occur in stored ``applied`` records are offered, so a
    choice always matches something; titles are the stored ones. A best
    practice is offered once per version and once for any version
    (``best_practice:<id>``, which the filter accepts too). ``selected``,
    the filter in force, is added when it is not among them, so the select
    never shows "Any" over filtered numbers.
    """
    rows = db.scalars(
        select(ChatMessage.applied)
        .where(ChatMessage.role == "assistant", ChatMessage.applied.is_not(None))
        .order_by(ChatMessage.created_at.desc())
        .limit(KNOWLEDGE_SCAN)
    )
    found: dict[str, str] = {}
    for applied in rows:
        if not isinstance(applied, Mapping):
            continue
        for key, kind, label in (
            ("best_practices", "best_practice", "Best practice"),
            ("memories", "memory", "Memory"),
        ):
            for item in applied.get(key) or []:
                if not isinstance(item, Mapping) or not item.get("id"):
                    continue
                version = item.get("version")
                tail = f":{version}" if isinstance(version, int) and kind == "best_practice" else ""
                value = f"{kind}:{item['id']}{tail}"
                title = str(item.get("title") or item["id"])[:80]
                suffix = f" v{version}" if tail else ""
                found.setdefault(value, f"{label} '{title}'{suffix}")
                if tail:
                    found.setdefault(f"{kind}:{item['id']}", f"{label} '{title}' (any version)")
    ordered = sorted(found.items(), key=lambda kv: kv[1].casefold())
    options = [{"value": v, "label": label} for v, label in ordered[:MAX_OPTIONS]]
    if selected and all(o["value"] != selected for o in options):
        options.insert(0, {"value": selected, "label": f"{selected} (from the address)"})
    return options
