"""Annotations: propose, review (accept, reject, edit), delete, list, chart state.

This is the service API the Phase 5 Analyst agent will call
(``propose``/``draw_annotations``, ``clear_agent``, ``get_chart_state``), and
what the JSON routes call today. The server is the source of truth: the
browser only renders what ``list`` returns and posts corrections back.

Status machine (who: h = human, a = agent):

    proposed --accept(h)--> accepted --edit(h)--> edited
        |  \\--edit(h)----------------------------^   |
        |   \\--reject(h)--> rejected <--reject(h)----+ (from accepted too)
        rejected --accept(h)--> accepted   (the human changed their mind)

Every change bumps ``version`` (an optimistic lock: a stale version is a
409 that carries the current annotation) and writes one annotation_events
row with the snapshot before and after. An edit also stores a diff per
point (bars moved, price moved, percent and ATR multiples) for the lessons
of Phase 6.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.db.base import utcnow
from app.db.models import Annotation, AnnotationEvent, Symbol
from app.services.chart import chart_settings, demo
from app.services.chart.adapter import clean_text, from_native, reject_viewport_keys, to_native
from app.services.chart.chart_settings import ChartTolerances, DemoSettings
from app.services.chart.common import (
    series_identity,
    timeframe_code,
    version_number,
    visible_on_codes,
)
from app.services.chart.errors import (
    ChartError,
    ChartValidationError,
    GeometryError,
    InvalidTransitionError,
    NotFoundError,
    VersionConflictError,
)
from app.services.chart.geometry import (
    BarSeries,
    parse_points,
    point_window,
    snap_human_points,
    validate_proposal,
)
from app.services.chart.semantics import canonical_semantic, role_for
from app.services.chart.symbols import SymbolService
from app.services.ohlcv_service import BarsRequestError

logger = logging.getLogger(__name__)

MAX_PROPOSALS: Final = 50
MAX_LABEL: Final = 120
MAX_NOTE: Final = 2000
MAX_REASON: Final = 1000
MAX_SOURCE_BYTES: Final = 16_384
# Bars loaded on each side of the anchors, so hints can name nearby bars.
HINT_PAD_BARS: Final = 12
DEMO_MODEL: Final = "demo"

EDITABLE: Final[frozenset[str]] = frozenset({"proposed", "accepted", "edited"})
ACCEPTABLE: Final[frozenset[str]] = frozenset({"proposed", "rejected"})
REJECTABLE: Final[frozenset[str]] = frozenset({"proposed", "accepted", "edited"})

Clock = Callable[[], datetime]


class BarsSource(Protocol):
    async def get_bars(
        self,
        db: Session,
        symbol: str,
        exchange: str,
        interval: str,
        from_ts: int,
        to_ts: int,
        *,
        request_id: str | None = None,
        warmup_bars: int = 0,
    ) -> Any: ...


# Serialisation.


def annotation_to_dict(row: Annotation) -> dict[str, Any]:
    """The normalized annotation: what the agent reads and the API returns."""
    return {
        "id": row.id,
        "symbol": row.symbol,
        "exchange": row.exchange,
        "timeframe": row.timeframe,
        "tool": row.tool,
        "semantic": row.semantic,
        "role": role_for(row.semantic),
        "author": row.author,
        "status": row.status,
        "points": [dict(p) for p in row.points or []],
        "label": row.label,
        "note": row.note,
        "visible_on": list(row.visible_on) if row.visible_on is not None else None,
        "source": row.source,
        "version": row.version,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "deleted": row.deleted_at is not None,
    }


def with_native(
    annotation: dict[str, Any], *, theme: str = "light", show_rejected: bool = False
) -> dict[str, Any]:
    """The annotation plus its openalgo-charts drawing and label companions."""
    native = to_native(annotation, theme=theme, show_rejected=show_rejected)
    return {**annotation, "native": native.drawing, "companions": native.companions}


def event_to_dict(row: AnnotationEvent) -> dict[str, Any]:
    return {
        "id": row.id,
        "annotation_id": row.annotation_id,
        "kind": row.kind,
        "actor": row.actor,
        "before": row.before,
        "after": row.after,
        "diff": row.diff,
        "reason": row.reason,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def _snapshot(row: Annotation) -> dict[str, Any]:
    """What an event records before and after a change."""
    return {
        "status": row.status,
        "version": row.version,
        "tool": row.tool,
        "semantic": row.semantic,
        "timeframe": row.timeframe,
        "points": [dict(p) for p in row.points or []],
        "label": row.label,
        "note": row.note,
        "visible_on": row.visible_on,
        "deleted": row.deleted_at is not None,
    }


# Input cleaning.


def _clean_source(source: Any) -> dict[str, Any] | None:
    """The provenance of a proposal: model, run_id, evidence (bounded JSON)."""
    if source is None:
        return None
    if not isinstance(source, Mapping):
        raise ChartValidationError("source must be an object with model, run_id and evidence")
    out: dict[str, Any] = {}
    for key in ("model", "run_id"):
        value = source.get(key)
        if value is not None:
            if not isinstance(value, str):
                raise ChartValidationError(f"source.{key} must be a string")
            out[key] = clean_text(value, 100)
    if "evidence" in source:
        out["evidence"] = source["evidence"]
    try:
        encoded = json.dumps(out, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ChartValidationError("source must be plain JSON") from exc
    if len(encoded.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise ChartValidationError(f"source is larger than {MAX_SOURCE_BYTES} bytes")
    return out


def _optional_text(value: Any, what: str, limit: int, *, multiline: bool = False) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ChartValidationError(f"{what} must be a string")
    text = clean_text(value, limit) if multiline else clean_text(value.replace("\n", " "), limit)
    return text or None


class _Item:
    """One proposal item after its non-geometric fields were checked."""

    __slots__ = ("label", "note", "points", "semantic", "tool", "visible_on")

    def __init__(self, raw: Any) -> None:
        if not isinstance(raw, Mapping):
            raise ChartValidationError("each annotation must be an object")
        reject_viewport_keys(raw)
        tool = raw.get("tool")
        if not isinstance(tool, str):
            raise ChartValidationError("tool is required")
        self.tool = tool.strip().lower()
        self.semantic = canonical_semantic(self.tool, raw.get("semantic"))
        self.label = _optional_text(raw.get("label"), "label", MAX_LABEL)
        self.note = _optional_text(raw.get("note"), "note", MAX_NOTE, multiline=True)
        if self.tool == "swing" and self.label is None:
            self.label = self.semantic
        if self.tool == "text" and self.label is None and self.note is None:
            raise ChartValidationError("a text note needs a label or a note")
        self.visible_on = visible_on_codes(raw.get("visible_on"))
        self.points = raw.get("points")


class AnnotationService:
    """Cheap to build per request; holds no state beyond its collaborators."""

    def __init__(
        self,
        ohlcv: BarsSource,
        *,
        symbols: SymbolService | None = None,
        indicators: Any | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._ohlcv = ohlcv
        self._symbols = symbols or SymbolService(None)
        self._indicators = indicators
        self._clock = clock or (lambda: datetime.now(UTC))

    # Bars.

    async def _bars(
        self, db: Session, symbol: str, exchange: str, timeframe: str, start: int, end: int
    ) -> tuple[list[dict[str, Any]], str]:
        """Bars for [start, end] and the timeframe's canonical code, or a validation error."""
        try:
            result = await self._ohlcv.get_bars(
                db, symbol, exchange, timeframe, max(0, start), max(start, end)
            )
        except BarsRequestError as exc:
            raise ChartValidationError(str(exc)) from exc
        bars = list(result.bars)
        if not bars and result.stats.errors:
            first = result.stats.errors[0]
            raise GeometryError(f"bars could not be loaded: {first.get('message', 'error')}")
        key = getattr(result, "key", None)
        return bars, str(getattr(key, "interval", timeframe))

    def _pad(self, db: Session, timeframe: str, exchange: str) -> int:
        from app.services.indicator_service import approx_lookback_seconds

        return approx_lookback_seconds(db, timeframe, exchange, HINT_PAD_BARS)

    async def _series(
        self,
        db: Session,
        symbol: str,
        exchange: str,
        timeframe: str,
        window: tuple[int, int],
        cache: dict[tuple[int, int], tuple[BarSeries, str]],
    ) -> tuple[BarSeries, str]:
        pad = self._pad(db, timeframe, exchange)
        span = (window[0] - pad, window[1] + pad)
        for (lo, hi), loaded in cache.items():
            if lo <= window[0] - pad // 2 and hi >= window[1] + pad // 2:
                return loaded
        bars, canonical = await self._bars(db, symbol, exchange, timeframe, *span)
        loaded = (BarSeries(bars), canonical)
        cache[span] = loaded
        return loaded

    async def _tick(
        self, db: Session, symbol: str, exchange: str, settings: ChartTolerances
    ) -> float:
        return await self._symbols.tick_size(db, symbol, exchange, settings)

    # Proposals.

    async def propose(
        self,
        db: Session,
        user_id: int,
        symbol: Any,
        exchange: Any,
        timeframe: Any,
        annotations: Any,
        *,
        source: Any = None,
        author: str = "agent",
    ) -> dict[str, Any]:
        """Validate and store proposals; returns ``{created, rejected}``.

        Each item is checked on its own: a bad anchor rejects that item
        with an error and hints (nearest bar times, allowed price range),
        and the others are still created.
        """
        sym, ex = series_identity(symbol, exchange)
        tf = timeframe_code(timeframe)
        if not isinstance(annotations, list) or not annotations:
            raise ChartValidationError("annotations must be a non-empty list")
        if len(annotations) > MAX_PROPOSALS:
            raise ChartValidationError(f"at most {MAX_PROPOSALS} annotations per call")
        if author not in ("agent", "human"):
            raise ChartValidationError("author must be agent or human")
        return await self._propose(
            db, user_id, sym, ex, tf, annotations, _clean_source(source), author, None
        )

    # The name the Phase 5 agent tool will use.
    draw_annotations = propose

    async def _propose(
        self,
        db: Session,
        user_id: int,
        symbol: str,
        exchange: str,
        timeframe: str,
        annotations: Sequence[Any],
        source: dict[str, Any] | None,
        author: str,
        preloaded: tuple[BarSeries, str] | None,
    ) -> dict[str, Any]:
        tolerances = chart_settings.load_tolerances(db)
        tick = await self._tick(db, symbol, exchange, tolerances)
        cache: dict[tuple[int, int], tuple[BarSeries, str]] = {}
        created: list[Annotation] = []
        rejected: list[dict[str, Any]] = []
        for index, raw in enumerate(annotations):
            try:
                item = _Item(raw)
                window = point_window(parse_points(item.tool, item.points))
                series, canonical = preloaded or await self._series(
                    db, symbol, exchange, timeframe, window, cache
                )
                points = validate_proposal(
                    item.tool, item.semantic, item.points, series, tick, tolerances
                )
            except ChartError as exc:
                rejected.append(
                    {
                        "index": index,
                        "error": exc.message,
                        "error_type": exc.error_type,
                        "hints": exc.hints,
                    }
                )
                continue
            now = utcnow()
            row = Annotation(
                id=str(uuid.uuid4()),
                user_id=user_id,
                symbol=symbol,
                exchange=exchange,
                timeframe=canonical,
                tool=item.tool,
                semantic=item.semantic,
                author=author,
                status="proposed" if author == "agent" else "accepted",
                points=points,
                label=item.label,
                note=item.note,
                visible_on=item.visible_on,
                source=source,
                created_at=now,
                updated_at=now,
            )
            db.add(row)
            db.flush()
            self._event(db, row, "proposed", author, before=None, after=_snapshot(row))
            created.append(row)
        db.commit()
        return {"created": [annotation_to_dict(r) for r in created], "rejected": rejected}

    async def demo_proposals(
        self,
        db: Session,
        user_id: int,
        symbol: Any,
        exchange: Any,
        timeframe: Any,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Agent-authored proposals computed from real bars (no agent exists yet).

        Earlier demo proposals still waiting for review on this timeframe are
        cleared first, so pressing the button twice does not stack copies.
        """
        sym, ex = series_identity(symbol, exchange)
        tf = timeframe_code(timeframe)
        saved = chart_settings.load_demo(db)
        try:
            settings = DemoSettings.model_validate({**saved.model_dump(), **dict(params or {})})
        except ValueError as exc:
            raise ChartValidationError(f"invalid demo parameters: {exc}") from exc
        now = int(self._clock().timestamp())
        from app.services.indicator_service import approx_lookback_seconds

        start = now - approx_lookback_seconds(db, tf, ex, settings.lookback_bars)
        bars, canonical = await self._bars(db, sym, ex, tf, start, now)
        bars = bars[-settings.lookback_bars :]
        minimum = settings.pivot_left + settings.pivot_right + 1
        if len(bars) < minimum:
            raise ChartValidationError(
                f"not enough bars for demo proposals ({len(bars)}, need {minimum})"
            )
        items, evidence = demo.build_proposals(bars, canonical, settings)
        self.clear_agent(db, user_id, sym, ex, canonical, actor="agent", source_model=DEMO_MODEL)
        source = {"model": DEMO_MODEL, "run_id": str(uuid.uuid4()), "evidence": evidence}
        if not items:
            return {"created": [], "rejected": []}
        return await self._propose(
            db, user_id, sym, ex, canonical, items, source, "agent", (BarSeries(bars), canonical)
        )

    # Review.

    def _row(self, db: Session, user_id: int, annotation_id: Any) -> Annotation:
        if not isinstance(annotation_id, str):
            raise NotFoundError("annotation not found")
        row = db.get(Annotation, annotation_id)
        if row is None or row.user_id != user_id:
            raise NotFoundError("annotation not found")
        return row

    def _live_row(self, db: Session, user_id: int, annotation_id: Any) -> Annotation:
        row = self._row(db, user_id, annotation_id)
        if row.deleted_at is not None:
            raise NotFoundError("annotation not found (deleted)")
        return row

    @staticmethod
    def _check_version(row: Annotation, version: Any) -> None:
        if version_number(version) != row.version:
            raise VersionConflictError(
                f"annotation changed (version {row.version}, request had {version})",
                current=annotation_to_dict(row),
            )

    @staticmethod
    def _check_transition(row: Annotation, allowed: frozenset[str], action: str) -> None:
        if row.status not in allowed:
            raise InvalidTransitionError(
                f"cannot {action} an annotation that is {row.status}",
                current=annotation_to_dict(row),
            )

    def _event(
        self,
        db: Session,
        row: Annotation,
        kind: str,
        actor: str,
        *,
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
        diff: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> None:
        db.add(
            AnnotationEvent(
                annotation_id=row.id,
                kind=kind,
                actor=actor,
                before=before,
                after=after,
                diff=diff,
                reason=reason,
                created_at=utcnow(),
            )
        )

    def _commit_change(
        self,
        db: Session,
        row: Annotation,
        kind: str,
        actor: str,
        before: dict[str, Any],
        **extra: Any,
    ) -> dict[str, Any]:
        """Flush the row (version check and bump), record the event, commit."""
        row.updated_at = utcnow()
        try:
            db.flush()
        except StaleDataError:
            # Another request changed the row between our read and write.
            db.rollback()
            fresh = db.get(Annotation, row.id)
            raise VersionConflictError(
                "annotation changed while saving",
                current=annotation_to_dict(fresh) if fresh is not None else None,
            ) from None
        self._event(db, row, kind, actor, before=before, after=_snapshot(row), **extra)
        db.commit()
        return annotation_to_dict(row)

    def accept(self, db: Session, user_id: int, annotation_id: Any, version: Any) -> dict[str, Any]:
        row = self._live_row(db, user_id, annotation_id)
        self._check_version(row, version)
        self._check_transition(row, ACCEPTABLE, "accept")
        before = _snapshot(row)
        row.status = "accepted"
        return self._commit_change(db, row, "accepted", "human", before)

    def reject(
        self, db: Session, user_id: int, annotation_id: Any, version: Any, reason: Any = None
    ) -> dict[str, Any]:
        row = self._live_row(db, user_id, annotation_id)
        self._check_version(row, version)
        self._check_transition(row, REJECTABLE, "reject")
        text = _optional_text(reason, "reason", MAX_REASON, multiline=True)
        before = _snapshot(row)
        row.status = "rejected"
        return self._commit_change(db, row, "rejected", "human", before, reason=text)

    async def edit(
        self,
        db: Session,
        user_id: int,
        annotation_id: Any,
        version: Any,
        points: Any = None,
        *,
        drawing: Any = None,
    ) -> dict[str, Any]:
        """Apply a human drag or resize: re-validate, snap, store the diff.

        ``points`` are ``[{time, price}]``; alternatively ``drawing`` is the
        dragged openalgo-charts drawing, of which only the anchors are read.
        A drag that changes nothing is not an edit and returns the
        annotation unchanged.
        """
        reject_viewport_keys({"points": points, "drawing": drawing})
        row = self._live_row(db, user_id, annotation_id)
        self._check_version(row, version)
        self._check_transition(row, EDITABLE, "edit")
        if drawing is not None:
            parsed = from_native(drawing)
            if parsed["id"] != row.id or parsed["tool"] != row.tool:
                raise ChartValidationError("the drawing does not belong to this annotation")
            points = parsed["points"]
        if points is None:
            raise ChartValidationError("points are required")
        raw = parse_points(row.tool, points)
        before_points = [dict(p) for p in row.points]
        window = point_window([*raw, *before_points])
        tolerances = chart_settings.load_tolerances(db)
        series, _ = await self._series(db, row.symbol, row.exchange, row.timeframe, window, {})
        tick = await self._tick(db, row.symbol, row.exchange, tolerances)
        snapped = snap_human_points(row.tool, points, series, tick)
        # An anchor the human did not move keeps its original provenance.
        new_points = [
            old if (old["time"], old["price"]) == (new["time"], new["price"]) else new
            for old, new in zip(before_points, snapped, strict=True)
        ]
        if new_points == before_points:
            return annotation_to_dict(row)
        diff = await self._diff(db, row, before_points, new_points, series, tolerances)
        before = _snapshot(row)
        row.points = new_points
        row.status = "edited"
        return self._commit_change(db, row, "edited", "human", before, diff=diff)

    async def _atr_lookup(
        self, db: Session, row: Annotation, window: tuple[int, int], period: int
    ) -> dict[int, float]:
        """ATR values by bar time over ``window``, or empty when not computable."""
        if self._indicators is None:
            return {}
        try:
            result = await self._indicators.compute_indicator(
                db,
                row.symbol,
                row.exchange,
                row.timeframe,
                "atr",
                {"period": period},
                window[0],
                window[1],
            )
        except Exception:
            # A diff without delta_atr is still a useful diff; never fail the edit.
            logger.info("ATR for an edit diff could not be computed", exc_info=True)
            return {}
        values = next(iter(result.get("outputs", {}).values()), [])
        return {
            int(t): float(v)
            for t, v in zip(result.get("time", []), values, strict=False)
            if v is not None
        }

    async def _diff(
        self,
        db: Session,
        row: Annotation,
        before: Sequence[Mapping[str, Any]],
        after: Sequence[Mapping[str, Any]],
        series: BarSeries,
        tolerances: ChartTolerances,
    ) -> dict[str, Any]:
        period = tolerances.diff_atr_period
        times = [int(p["time"]) for p in (*before, *after)]
        atr = await self._atr_lookup(db, row, (min(times), max(times)), period)
        points: list[dict[str, Any]] = []
        for old, new in zip(before, after, strict=True):
            old_index, new_index = (
                series.index_of(int(old["time"])),
                series.index_of(int(new["time"])),
            )
            old_price, new_price = float(old["price"]), float(new["price"])
            delta = round(new_price - old_price, 10)
            at = _value_at(atr, int(old["time"]))
            points.append(
                {
                    "delta_time_bars": (
                        new_index - old_index
                        if old_index is not None and new_index is not None
                        else None
                    ),
                    "delta_price": delta,
                    "delta_price_pct": round(delta / old_price * 100, 6) if old_price else None,
                    "delta_atr": round(delta / at, 6) if at else None,
                    "atr": round(at, 10) if at else None,
                }
            )
        return {"timeframe": row.timeframe, "atr_period": period, "points": points}

    # Deletion.

    def delete(
        self, db: Session, user_id: int, annotation_id: Any, version: Any, *, actor: str = "human"
    ) -> dict[str, Any]:
        row = self._live_row(db, user_id, annotation_id)
        self._check_version(row, version)
        before = _snapshot(row)
        row.deleted_at = utcnow()
        return self._commit_change(db, row, "deleted", actor, before)

    def restore(
        self, db: Session, user_id: int, annotation_id: Any, version: Any
    ) -> dict[str, Any]:
        row = self._row(db, user_id, annotation_id)
        self._check_version(row, version)
        if row.deleted_at is None:
            raise InvalidTransitionError(
                "annotation is not deleted", current=annotation_to_dict(row)
            )
        before = _snapshot(row)
        row.deleted_at = None
        return self._commit_change(db, row, "restored", "human", before)

    def clear_agent(
        self,
        db: Session,
        user_id: int,
        symbol: Any,
        exchange: Any,
        timeframe: Any = None,
        *,
        actor: str = "human",
        source_model: str | None = None,
    ) -> list[str]:
        """Soft-delete agent proposals still waiting for review; returns their ids.

        Accepted, edited and rejected drawings are kept: they carry the
        human's judgement.
        """
        sym, ex = series_identity(symbol, exchange)
        tf = timeframe_code(timeframe) if timeframe not in (None, "") else None
        stmt = select(Annotation).where(
            Annotation.user_id == user_id,
            Annotation.symbol == sym,
            Annotation.exchange == ex,
            Annotation.author == "agent",
            Annotation.status == "proposed",
            Annotation.deleted_at.is_(None),
        )
        if tf is not None:
            stmt = stmt.where(Annotation.timeframe == tf)
        cleared: list[str] = []
        for row in db.scalars(stmt):
            if source_model is not None and (row.source or {}).get("model") != source_model:
                continue
            before = _snapshot(row)
            row.deleted_at = utcnow()
            row.updated_at = utcnow()
            db.flush()
            self._event(
                db, row, "deleted", actor, before=before, after=_snapshot(row), reason="cleared"
            )
            cleared.append(row.id)
        db.commit()
        return cleared

    # Reading.

    def get(self, db: Session, user_id: int, annotation_id: Any) -> dict[str, Any]:
        return annotation_to_dict(self._row(db, user_id, annotation_id))

    def list_annotations(
        self,
        db: Session,
        user_id: int,
        symbol: Any,
        exchange: Any,
        timeframe: Any = None,
        *,
        include_rejected: bool = False,
    ) -> list[dict[str, Any]]:
        """Live annotations of a symbol, oldest first.

        With ``timeframe``, only those visible on it: ``visible_on`` is null
        (every timeframe) or lists it.
        """
        sym, ex = series_identity(symbol, exchange)
        tf = timeframe_code(timeframe) if timeframe not in (None, "") else None
        stmt = (
            select(Annotation)
            .where(
                Annotation.user_id == user_id,
                Annotation.symbol == sym,
                Annotation.exchange == ex,
                Annotation.deleted_at.is_(None),
            )
            .order_by(Annotation.created_at, Annotation.id)
        )
        if not include_rejected:
            stmt = stmt.where(Annotation.status != "rejected")
        out: list[dict[str, Any]] = []
        for row in db.scalars(stmt):
            if tf is not None and row.visible_on is not None and tf not in row.visible_on:
                continue
            out.append(annotation_to_dict(row))
        return out

    def events(self, db: Session, user_id: int, annotation_id: Any) -> list[dict[str, Any]]:
        row = self._row(db, user_id, annotation_id)
        stmt = (
            select(AnnotationEvent)
            .where(AnnotationEvent.annotation_id == row.id)
            .order_by(AnnotationEvent.id)
        )
        return [event_to_dict(e) for e in db.scalars(stmt)]

    def get_chart_state(
        self,
        db: Session,
        user_id: int,
        symbol: Any,
        exchange: Any,
        *,
        topdown_stack: Sequence[str],
    ) -> dict[str, Any]:
        """The normalized chart state the agent reads (no native drawings)."""
        from app.services.chart import chart_indicator_service, chart_state_service

        state = chart_state_service.get_state(db, user_id, symbol, exchange)
        # Only the cached tick size: reading the state must never wait on
        # OpenAlgo. The first proposal or edit fills the cache.
        cached = db.get(Symbol, (state["symbol"], state["exchange"]))
        tick_size = float(cached.tick_size) if cached is not None and cached.tick_size else None
        return {
            "symbol": state["symbol"],
            "exchange": state["exchange"],
            "timeframe": state["timeframe"],
            "layout": state["layout"],
            "topdown_stack": list(topdown_stack),
            "visible_range": state["visible_range"],
            "indicators": chart_indicator_service.list_indicators(db, user_id, symbol, exchange),
            "annotations": self.list_annotations(db, user_id, symbol, exchange),
            "version": state["version"],
            "tick_size": tick_size,
        }


def _value_at(values: Mapping[int, float], time: int) -> float | None:
    """The value at ``time``, else the latest one before it."""
    if time in values:
        return values[time]
    earlier = [t for t in values if t <= time]
    return values[max(earlier)] if earlier else None
