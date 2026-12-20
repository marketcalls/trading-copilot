"""Measure: per-turn review counters and per-proposal outcomes (Phase 9 charts them).

``turn_metrics`` has one row per assistant answer:

* ``proposed``: drawings the answer proposed (written when the turn ends);
* ``accepted``, ``rejected``, ``edited``: how many of those drawings stand
  in each review status now. They are recomputed from the annotations and
  their events every time the user reviews one of them
  (``on_annotation_event``, called by the annotation service after each
  committed review), so a drawing that was edited and later rejected counts
  once, as rejected;
* ``edit_distance``: per drawing that stands edited now (not rejected,
  not deleted: a rejected drawing has no final geometry to measure, and
  counting it would double count it beside the rejected counter), the
  number of human edits and the net distance between the proposed and the
  final geometry. ``bars``, ``pct`` and ``atr`` are all on the same basis:
  the largest net move of any one anchor point, so dragging a point away
  and back measures zero and two drags the same way add up;
* ``lessons_created``: lessons the turn's capture created.

Per-proposal outcomes need no table of their own: the proposal row keeps
its status, decision time, edit distance and evidence; ``proposal_outcomes``
summarises them.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import (
    Annotation,
    AnnotationEvent,
    ChatMessage,
    Lesson,
    Proposal,
    TurnMetric,
)

logger = logging.getLogger(__name__)


def _row(db: Session, message_id: str) -> TurnMetric:
    row = db.get(TurnMetric, message_id)
    if row is None:
        now = utcnow()
        row = TurnMetric(
            message_id=message_id,
            proposed=0,
            accepted=0,
            rejected=0,
            edited=0,
            lessons_created=0,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
    return row


def record_turn(db: Session, message_id: str, *, proposed: int, lessons_created: int) -> TurnMetric:
    """Write the counters a finished turn knows (review counts start from the data). Commits."""
    row = _row(db, message_id)
    row.proposed = max(0, int(proposed))
    row.lessons_created = max(int(lessons_created), _lessons_since_turn(db, message_id))
    _fill_reviews(db, row)
    row.updated_at = utcnow()
    db.commit()
    return row


def _lessons_since_turn(db: Session, message_id: str) -> int:
    """Lessons of the answer's chat created since the answer started.

    Covers lessons a tool created mid-turn (a note, a chat revision) as well
    as those the end-of-turn capture created.
    """
    message = db.get(ChatMessage, message_id)
    if message is None or message.created_at is None:
        return 0
    count = db.scalar(
        select(func.count())
        .select_from(Lesson)
        .where(Lesson.session_id == message.session_id, Lesson.created_at >= message.created_at)
    )
    return int(count or 0)


def _number(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


def _diff_points(event: AnnotationEvent) -> list[Mapping[str, Any]]:
    diff = event.diff if isinstance(event.diff, Mapping) else {}
    return [p if isinstance(p, Mapping) else {} for p in diff.get("points") or []]


def _snapshot_points(snapshot: Any) -> list[Mapping[str, Any]]:
    if not isinstance(snapshot, Mapping):
        return []
    return [p for p in snapshot.get("points") or [] if isinstance(p, Mapping)]


def _largest(values: list[float | None]) -> float | None:
    known = [abs(v) for v in values if v is not None]
    return round(max(known), 6) if known else None


def _point_net(
    index: int,
    proposed: Mapping[str, Any] | None,
    final: Mapping[str, Any] | None,
    events: list[AnnotationEvent],
) -> tuple[float | None, float | None, float | None]:
    """(net bars, net percent, net ATR) of one anchor point from proposal to final.

    Bars: the signed per-edit bar deltas add up exactly (each is a
    difference of bar indexes on the same series), so their sum is the net
    move. Price: final minus proposed price, in percent of the proposed
    price and in ATR at proposal time (the ATR the first edit measured at
    the proposed point), so both units describe the same net change.
    """
    per_edit = [pts[index] if index < len(pts) else {} for pts in map(_diff_points, events)]
    moved = [m.get("delta_time_bars") for m in per_edit if m]
    bars: float | None = None
    if moved and all(isinstance(m, int) and not isinstance(m, bool) for m in moved):
        bars = float(sum(moved))
    old_price = _number(proposed.get("price")) if proposed else None
    new_price = _number(final.get("price")) if final else None
    if old_price is None or new_price is None:
        return bars, None, None
    delta = new_price - old_price
    pct = delta / old_price * 100 if old_price else None
    atr_at_proposal = _number(per_edit[0].get("atr")) if per_edit and per_edit[0] else None
    atr = delta / atr_at_proposal if atr_at_proposal else None
    return bars, pct, atr


def _edit_size(events: list[AnnotationEvent], current: Any = None) -> dict[str, Any]:
    """Net size of the human edits of one drawing: proposed geometry against final geometry.

    The proposed geometry is the ``before`` of the first human edit; the
    final one is ``current`` (the drawing's points now) or, failing that,
    the ``after`` of the last edit.
    """
    proposed = _snapshot_points(events[0].before) if events else []
    final = [p for p in current or [] if isinstance(p, Mapping)] or (
        _snapshot_points(events[-1].after) if events else []
    )
    count = max(len(proposed), len(final), *(len(_diff_points(e)) for e in events))
    nets = [
        _point_net(
            i,
            proposed[i] if i < len(proposed) else None,
            final[i] if i < len(final) else None,
            events,
        )
        for i in range(count)
    ]
    bars = _largest([n[0] for n in nets])
    return {
        "edits": len(events),
        "bars": int(bars) if bars is not None else 0,
        "pct": _largest([n[1] for n in nets]),
        "atr": _largest([n[2] for n in nets]),
    }


def _annotations_of(db: Session, message: ChatMessage) -> list[Annotation]:
    created = (message.annotations or {}).get("created") if message.annotations else None
    ids = [str(i) for i in created or [] if isinstance(i, str)]
    if not ids:
        return []
    return list(
        db.scalars(select(Annotation).where(Annotation.id.in_(ids), Annotation.author == "agent"))
    )


def _fill_reviews(db: Session, row: TurnMetric) -> None:
    message = db.get(ChatMessage, row.message_id)
    if message is None:
        return
    counts = {"accepted": 0, "rejected": 0, "edited": 0}
    distances: dict[str, Any] = {}
    for annotation in _annotations_of(db, message):
        if annotation.deleted_at is None and annotation.status in counts:
            counts[annotation.status] += 1
        edits = list(
            db.scalars(
                select(AnnotationEvent)
                .where(
                    AnnotationEvent.annotation_id == annotation.id,
                    AnnotationEvent.kind == "edited",
                    AnnotationEvent.actor == "human",
                )
                .order_by(AnnotationEvent.id)
            )
        )
        # Only a drawing that stands edited has a final geometry to measure
        # (and is the one the 'edited' counter counts).
        if edits and annotation.deleted_at is None and annotation.status == "edited":
            distances[annotation.id] = _edit_size(edits, annotation.points)
    row.accepted, row.rejected, row.edited = (
        counts["accepted"],
        counts["rejected"],
        counts["edited"],
    )
    row.edit_distance = distances or None


def refresh_turn(db: Session, message_id: str) -> TurnMetric | None:
    """Recompute the review counters of one answer from its drawings. Commits."""
    message = db.get(ChatMessage, message_id)
    if message is None or message.role != "assistant":
        return None
    row = _row(db, message_id)
    if not row.proposed:
        row.proposed = len(_annotations_of(db, message))
    _fill_reviews(db, row)
    row.updated_at = utcnow()
    db.commit()
    return row


def on_annotation_event(db: Session, annotation: Annotation) -> None:
    """After a committed review of an agent drawing: refresh its answer's counters.

    Never raises: metrics must not fail a review.
    """
    if annotation.author != "agent":
        return
    try:
        from app.services.lessons.capture import agent_message_for

        message = agent_message_for(db, annotation)
        if message is not None:
            refresh_turn(db, message.id)
    except Exception:
        logger.exception("Turn metrics could not be refreshed for annotation %s", annotation.id)
        db.rollback()


def turn_metrics(db: Session, message_id: str) -> dict[str, Any] | None:
    row = db.get(TurnMetric, message_id)
    if row is None:
        return None
    return {
        "message_id": row.message_id,
        "proposed": row.proposed,
        "accepted": row.accepted,
        "rejected": row.rejected,
        "edited": row.edited,
        "edit_distance": row.edit_distance,
        "lessons_created": row.lessons_created,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def proposal_outcomes(db: Session) -> dict[str, Any]:
    """Counts of proposals by kind and status, and the mean edit distance of edited ones."""
    by_kind: dict[str, dict[str, int]] = {}
    for kind, status, count in db.execute(
        select(Proposal.kind, Proposal.status, func.count()).group_by(
            Proposal.kind, Proposal.status
        )
    ):
        by_kind.setdefault(kind, {})[status] = int(count)
    mean_edit = db.scalar(
        select(func.avg(Proposal.edit_distance)).where(Proposal.status == "edited")
    )
    return {
        "by_kind": by_kind,
        "mean_edit_distance": round(float(mean_edit), 4) if mean_edit is not None else None,
    }
