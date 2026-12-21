"""Pure aggregations over metric records (no database access here).

Conventions, so a number on the dashboard always means one thing:

* A rate is ``numerator / denominator`` rounded to 4 places, and None (shown
  as a blank, never as 0) when the denominator is 0. Each rate travels with
  its numerator and denominator so the page can say "3 of 4".
* Review rates use the drawings the user has reviewed so far (accepted,
  rejected or edited); drawings still waiting for a review are counted as
  ``proposed`` only.
* Edit distance is per edited drawing: the bars its points moved (summed
  over the user's edits) and its largest price move in ATR multiples
  (drawings without an ATR value at the time are left out of the ATR mean,
  and the count of those that had one is returned).
* Lessons per session divides the lessons of a period by the chat sessions
  active in it (a session with an analysis or a lesson in that period).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from statistics import fmean
from typing import Any, Final

from app.services.metrics.buckets import Bucket, bucket_key
from app.services.metrics.records import (
    AnalysisRecord,
    LessonRecord,
    ProposalRecord,
    RejectionRecord,
    ReplayRecord,
)

NO_REASON: Final = "No reason given"
APPROVED_STATUSES: Final = frozenset({"approved", "edited"})


def ratio(numerator: float, denominator: float) -> float | None:
    if not denominator:
        return None
    return round(numerator / denominator, 4)


def mean(values: Iterable[float | int | None]) -> float | None:
    numbers = [float(v) for v in values if v is not None]
    return round(fmean(numbers), 4) if numbers else None


def group_by_bucket[T](
    items: Iterable[T], when: Callable[[T], datetime | None], bucket: Bucket
) -> dict[str, list[T]]:
    """Items by the IST bucket key of ``when(item)``; items without a time are dropped."""
    out: dict[str, list[T]] = defaultdict(list)
    for item in items:
        moment = when(item)
        if moment is not None:
            out[bucket_key(moment, bucket)].append(item)
    return dict(out)


# ----------------------------------------------------------------- reviews


def review_totals(analyses: Sequence[AnalysisRecord]) -> dict[str, Any]:
    """Drawings proposed and reviewed, and the acceptance, rejection and edit rates.

    Drawings of an answer that ended in an error after proposing them count
    like any other (they are on the chart and were reviewed); the answer
    itself is not counted in ``analyses``, and ``unfinished_proposed`` says
    how many drawings came from such answers.
    """
    proposed = sum(a.proposed for a in analyses)
    accepted = sum(a.accepted for a in analyses)
    rejected = sum(a.rejected for a in analyses)
    edited = sum(a.edited for a in analyses)
    reviewed = accepted + rejected + edited
    return {
        "analyses": sum(1 for a in analyses if a.complete),
        "unfinished_proposed": sum(a.proposed for a in analyses if not a.complete),
        "proposed": proposed,
        "reviewed": reviewed,
        "accepted": accepted,
        "rejected": rejected,
        "edited": edited,
        "acceptance_rate": ratio(accepted, reviewed),
        "rejection_rate": ratio(rejected, reviewed),
        "edit_rate": ratio(edited, reviewed),
    }


def edit_distance(analyses: Sequence[AnalysisRecord]) -> dict[str, Any]:
    """Mean bars moved and mean largest ATR move per edited drawing."""
    edits = [e for a in analyses for e in a.edits]
    atr_values = [e.atr for e in edits if e.atr is not None]
    return {
        "edited_drawings": len(edits),
        "mean_bars": mean(e.bars for e in edits),
        "mean_atr": mean(atr_values),
        "atr_samples": len(atr_values),
    }


# ----------------------------------------------------------------- applied


def _items(applied: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    value = applied.get(key)
    return [i for i in value if isinstance(i, Mapping)] if isinstance(value, list) else []


def applied_counts(analyses: Sequence[AnalysisRecord]) -> dict[str, Any]:
    """Mean memories, best practices and skills applied per analysis (from ``applied``).

    A skill is "applied" when it was listed in the answer's context and
    "followed" when the answer actually used its procedure. Only complete
    analyses count (an answer that failed half way cited nothing).
    """
    analyses = [a for a in analyses if a.complete]
    n = len(analyses)
    best = [len(_items(a.applied, "best_practices")) for a in analyses]
    memories = [len(_items(a.applied, "memories")) for a in analyses]
    skills = [len(_items(a.applied, "skills")) for a in analyses]
    followed = [
        sum(1 for s in _items(a.applied, "skills") if s.get("followed") is True) for a in analyses
    ]
    cited = 0
    listed = 0
    for a in analyses:
        for key in ("memories", "best_practices", "skills"):
            for item in _items(a.applied, key):
                if "cited" in item:
                    listed += 1
                    cited += 1 if item.get("cited") is True else 0
    return {
        "analyses": n,
        "best_practices_per_analysis": ratio(sum(best), n),
        "memories_per_analysis": ratio(sum(memories), n),
        "skills_per_analysis": ratio(sum(skills), n),
        "skills_followed_per_analysis": ratio(sum(followed), n),
        "best_practices_total": sum(best),
        "skills_total": sum(skills),
        "skills_followed_total": sum(followed),
        "cited_rate": ratio(cited, listed),
    }


# ----------------------------------------------------------------- lessons


def lessons_per_session(
    lessons: Sequence[LessonRecord], analyses: Sequence[AnalysisRecord]
) -> dict[str, Any]:
    sessions = {a.session_id for a in analyses} | {
        lesson.session_id for lesson in lessons if lesson.session_id
    }
    return {
        "lessons": len(lessons),
        "sessions": len(sessions),
        "lessons_per_session": ratio(len(lessons), len(sessions)),
    }


# ----------------------------------------------------------------- rejection reasons


def rejection_reasons(rows: Sequence[RejectionRecord], limit: int = 20) -> list[dict[str, Any]]:
    """Reasons grouped case-insensitively, most frequent first.

    The label is the first spelling seen. Rejections with no reason are
    grouped as "No reason given".
    """
    counts: Counter[str] = Counter()
    labels: dict[str, str] = {}
    for row in rows:
        label = row.reason or NO_REASON
        key = label.casefold() if row.reason else ""
        counts[key] += 1
        labels.setdefault(key, label)
    total = sum(counts.values())
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], labels[kv[0]].casefold()))
    return [
        {
            "reason": labels[key],
            "count": count,
            "share": ratio(count, total),
            "given": key != "",
        }
        for key, count in ordered[:limit]
    ]


# ----------------------------------------------------------------- proposals


def proposal_outcomes(rows: Sequence[ProposalRecord]) -> dict[str, Any]:
    """Approved (as proposed or after an edit), rejected and pending proposals."""
    by_status = Counter(r.status for r in rows)
    approved = by_status.get("approved", 0)
    edited = by_status.get("edited", 0)
    rejected = by_status.get("rejected", 0)
    decided = approved + edited + rejected
    by_kind: dict[str, Counter[str]] = defaultdict(Counter)
    for r in rows:
        by_kind[r.kind][r.status] += 1
    return {
        "approved": approved,
        "edited": edited,
        "approved_total": approved + edited,
        "rejected": rejected,
        "pending": by_status.get("pending", 0),
        "decided": decided,
        "approval_rate": ratio(approved + edited, decided),
        "mean_edit_distance": mean(r.edit_distance for r in rows if r.status == "edited"),
        "by_kind": {k: dict(v) for k, v in sorted(by_kind.items())},
    }


# ----------------------------------------------------------------- skill replays


def replay_versions(rows: Sequence[ReplayRecord]) -> list[dict[str, Any]]:
    """Per skill, its versions in order with the latest finished replay of each.

    ``change`` is the pass rate difference from the skill's previous listed
    version (None when either rate is unknown).
    """
    latest: dict[tuple[str, int], ReplayRecord] = {}
    runs: Counter[tuple[str, int]] = Counter()
    for row in rows:
        key = (row.skill_id, row.version)
        runs[key] += 1
        current = latest.get(key)
        if current is None or (row.finished_at, row.run_id) > (
            current.finished_at,
            current.run_id,
        ):
            latest[key] = row
    skills: dict[str, list[ReplayRecord]] = defaultdict(list)
    for row in latest.values():
        skills[row.skill_id].append(row)
    out: list[dict[str, Any]] = []
    for skill_id, versions in skills.items():
        versions.sort(key=lambda r: r.version)
        items: list[dict[str, Any]] = []
        previous: float | None = None
        for r in versions:
            change = (
                round(r.pass_rate - previous, 4)
                if r.pass_rate is not None and previous is not None
                else None
            )
            items.append(
                {
                    "version": r.version,
                    "status": r.version_status,
                    "pass_rate": r.pass_rate,
                    "matched": r.lessons_matched,
                    "passed": r.lessons_passed,
                    "runs": runs[(skill_id, r.version)],
                    "model": model_label(r.provider, r.slug),
                    "finished_at": r.finished_at.isoformat(),
                    "change": change,
                }
            )
            if r.pass_rate is not None:
                previous = r.pass_rate
        newest = versions[-1]
        out.append(
            {
                "skill_id": skill_id,
                "name": newest.skill_name,
                "title": newest.skill_title,
                "versions": items,
            }
        )
    out.sort(key=lambda s: (str(s["title"]).casefold(), s["skill_id"]))
    return out


# ----------------------------------------------------------------- models


def model_key(provider: str | None, slug: str | None) -> str:
    """A stable key for a (provider, slug) pair; the empty key when no model was recorded."""
    if not slug:
        return ""
    return f"{provider}:{slug}" if provider else slug


def model_label(provider: str | None, slug: str | None) -> str:
    if not slug:
        return "Not recorded"
    return f"{slug} ({provider})" if provider else slug


# ----------------------------------------------------------------- series


def series[T](
    keys: Sequence[str],
    grouped: Mapping[str, Sequence[T]],
    compute: Callable[[Sequence[T]], dict[str, Any]],
    value: str,
    extra: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """One point per bucket key: ``{bucket, value, <extra fields>}``.

    A bucket with no items gets value None for a rate (so the line breaks)
    and the computed zero for a count; ``compute`` decides by what it
    returns for an empty list.
    """
    points: list[dict[str, Any]] = []
    for key in keys:
        result = compute(grouped.get(key, []))
        point: dict[str, Any] = {"bucket": key, "value": result.get(value)}
        for name in extra:
            point[name] = result.get(name)
        points.append(point)
    return points
