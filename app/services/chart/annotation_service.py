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

After an accept, reject or edit is committed, the event is handed to lesson
capture (app/services/lessons/capture.py). Capture runs after the commit
and its failures are logged and swallowed: a lesson is a by-product of the
review and must never undo or fail it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Final, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.adapters.openalgo import exchanges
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
    snap_human_points,
    time_label,
    validate_proposal,
)
from app.services.chart.semantics import canonical_semantic, role_for
from app.services.chart.symbols import SymbolService
from app.services.ohlcv_service import DEFAULT_HISTORY_FLOOR, BarsRequestError, default_range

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
# Event kinds handed to lesson capture after their commit.
CAPTURED_KINDS: Final[frozenset[str]] = frozenset({"accepted", "rejected", "edited"})


@dataclass(frozen=True, slots=True)
class ChatInstruction:
    """An edit the agent applies on the user's chat instruction (revise_annotation).

    ``text`` is the user's instruction, recorded as the event's reason;
    ``message_id`` is the user message of the turn, which groups the
    correction into that turn's lesson.
    """

    text: str
    message_id: str | None = None
    # The model's own one-line restatement, kept in the diff and never as
    # the human's instruction.
    restatement: str | None = None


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
    """The annotation plus its openalgo-charts drawings.

    ``native`` and ``companions`` are the drawings in the requested theme
    (the contract field). ``native_themes`` carries the same drawings for
    both themes, so a page can follow a light/dark switch without another
    round trip; the browser renders only these, so there is one mapping.
    """
    themes = {
        name: to_native(annotation, theme=name, show_rejected=show_rejected)
        for name in ("light", "dark")
    }
    chosen = themes["dark" if theme == "dark" else "light"]
    return {
        **annotation,
        "theme": "dark" if theme == "dark" else "light",
        "native": chosen.drawing,
        "companions": chosen.companions,
        "native_themes": {
            name: {"native": native.drawing, "companions": native.companions}
            for name, native in themes.items()
        },
    }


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


def _merge(windows: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Overlapping or touching windows joined, sorted by start."""
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(windows):
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


class _BarWindows:
    """The bars one request has loaded, by window, under a fetch budget.

    Trend lines, rays, levels, notes and swings are validated on their
    anchor bars alone, so only a short window around each anchor is
    loaded; zones need every bar they cover. Each window not already
    covered costs one get_bars call (which may reach OpenAlgo), and the
    budget caps how many one request may make.
    """

    def __init__(
        self,
        service: AnnotationService,
        db: Session,
        symbol: str,
        exchange: str,
        timeframe: str,
        budget: int,
    ) -> None:
        self._service = service
        self._db = db
        self._symbol = symbol
        self._exchange = exchange
        self._timeframe = timeframe
        self._budget = budget
        self._spans: list[tuple[int, int]] = []
        self._bars: dict[int, Mapping[str, Any]] = {}
        self.canonical = timeframe
        self.fetches = 0

    def _covered(self, lo: int, hi: int) -> bool:
        return any(a <= lo and hi <= b for a, b in self._spans)

    async def series(self, windows: Iterable[tuple[int, int]]) -> tuple[BarSeries, str]:
        missing = [w for w in _merge(windows) if not self._covered(*w)]
        if self.fetches + len(missing) > self._budget:
            raise GeometryError(
                f"this request already loaded {self.fetches} bar windows (limit "
                f"{self._budget}); send the remaining drawings in another call",
                hints={"max_fetch_windows": self._budget},
            )
        for lo, hi in missing:
            bars, canonical = await self._service._bars(
                self._db, self._symbol, self._exchange, self._timeframe, lo, hi
            )
            self.fetches += 1
            self._spans.append((lo, hi))
            self.canonical = canonical
            for bar in bars:
                self._bars[int(bar["time"])] = bar
        return BarSeries(list(self._bars.values())), self.canonical


class AnnotationService:
    """Cheap to build per request; holds no state beyond its collaborators."""

    def __init__(
        self,
        ohlcv: BarsSource,
        *,
        symbols: SymbolService | None = None,
        indicators: Any | None = None,
        clock: Clock | None = None,
        history_floor: date | None = None,
    ) -> None:
        self._ohlcv = ohlcv
        self._symbols = symbols or SymbolService(None)
        self._indicators = indicators
        self._clock = clock or (lambda: datetime.now(UTC))
        # What lesson capture did for the last review call (see _capture).
        self.last_lesson: Any = None
        # The OHLCV service never looks back past this day, so an anchor
        # before it can never be a bar (and must not trigger a fetch).
        self._floor = exchanges.ist_day_start(history_floor or DEFAULT_HISTORY_FLOOR)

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

    def _windows(
        self, db: Session, tool: str, times: Sequence[int], timeframe: str, exchange: str
    ) -> list[tuple[int, int]]:
        """Bar windows a proposal needs: the whole span for a zone, else each anchor."""
        pad = self._pad(db, timeframe, exchange)
        if tool == "zone":
            return [(min(times) - pad, max(times) + pad)]
        return [(t - pad, t + pad) for t in times]

    def _check_anchor_times(
        self,
        db: Session,
        times: Sequence[int],
        timeframe: str,
        exchange: str,
        tolerances: ChartTolerances,
    ) -> None:
        """Refuse anchors before the history floor or spread over too many bars.

        Both are checked before any bar is loaded: either would otherwise
        make the server fetch years of history for one drawing.
        """
        from app.services.indicator_service import approx_lookback_seconds

        for i, ts in enumerate(times):
            if ts < self._floor:
                raise GeometryError(
                    f"point {i}: {time_label(ts)} is before the oldest history the app "
                    f"loads ({time_label(self._floor)})",
                    hints={
                        "point": i,
                        "history_floor": {"time": self._floor, "label": time_label(self._floor)},
                    },
                )
        limit_bars = tolerances.max_anchor_span_bars
        limit = approx_lookback_seconds(db, timeframe, exchange, limit_bars)
        if times and max(times) - min(times) > limit:
            raise GeometryError(
                f"the anchors span more than about {limit_bars} bars of {timeframe}; "
                "draw it on a higher timeframe or with closer anchors",
                hints={"max_anchor_span_bars": limit_bars},
            )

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
        windows = _BarWindows(self, db, symbol, exchange, timeframe, tolerances.max_fetch_windows)
        created: list[Annotation] = []
        rejected: list[dict[str, Any]] = []
        for index, raw in enumerate(annotations):
            try:
                item = _Item(raw)
                times = [p.time for p in parse_points(item.tool, item.points)]
                if preloaded is not None:
                    series, canonical = preloaded
                else:
                    self._check_anchor_times(db, times, timeframe, exchange, tolerances)
                    series, canonical = await windows.series(
                        self._windows(db, item.tool, times, timeframe, exchange)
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
            except Exception:
                # One hallucinated item must never fail the whole call: the
                # items before it may already be committed (get_bars commits
                # its cache writes on this session), and the caller needs
                # their ids. The item is reported as rejected instead.
                logger.exception("Unexpected error validating proposal item %d", index)
                rejected.append(
                    {
                        "index": index,
                        "error": "this item could not be validated (internal error)",
                        "error_type": "internal_error",
                        "hints": {},
                    }
                )
                continue
            # The annotation must show on its own timeframe's chart: that is
            # the only chart where the human can drag it to correct it.
            visible_on = item.visible_on
            if visible_on is not None and canonical not in visible_on:
                visible_on = [canonical, *visible_on]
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
                visible_on=visible_on,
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
        clock_now = self._clock()
        now = int(clock_now.timestamp())
        from app.services.indicator_service import approx_lookback_seconds

        # Never older than the chart's own default window for the timeframe:
        # a proposal the chart has not loaded cannot be reviewed in place.
        start = max(
            now - approx_lookback_seconds(db, tf, ex, settings.lookback_bars),
            default_range(tf, clock_now)[0],
        )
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
    ) -> AnnotationEvent:
        event = AnnotationEvent(
            annotation_id=row.id,
            kind=kind,
            actor=actor,
            before=before,
            after=after,
            diff=diff,
            reason=reason,
            created_at=utcnow(),
        )
        db.add(event)
        return event

    def _commit_change(
        self,
        db: Session,
        row: Annotation,
        kind: str,
        actor: str,
        before: dict[str, Any],
        *,
        instruction: ChatInstruction | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Flush the row (version check and bump), record the event, commit.

        A review event is then handed to lesson capture (after the commit).
        """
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
        event = self._event(db, row, kind, actor, before=before, after=_snapshot(row), **extra)
        db.commit()
        result = annotation_to_dict(row)
        if kind in CAPTURED_KINDS:
            self._capture(db, row, event, instruction)
            # Review counters of the answer that proposed it (never raises).
            from app.services.learning import metrics

            metrics.on_annotation_event(db, row)
        return result

    def _capture(
        self,
        db: Session,
        row: Annotation,
        event: AnnotationEvent,
        instruction: ChatInstruction | None,
    ) -> None:
        """Hand a committed review event to lesson capture; never fails the review.

        ``last_lesson`` keeps what capture did, so a caller (the
        revise_annotation tool) can tell the browser about the lesson.
        """
        self.last_lesson = None
        try:
            from app.services.lessons import capture

            self.last_lesson = capture.on_annotation_event(
                db,
                row,
                event,
                via_chat=instruction is not None,
                turn_message_id=instruction.message_id if instruction is not None else None,
            )
        except Exception:
            logger.exception("Lesson capture failed for annotation %s", row.id)
            with contextlib.suppress(Exception):
                db.rollback()

    def accept(self, db: Session, user_id: int, annotation_id: Any, version: Any) -> dict[str, Any]:
        # A lesson from an earlier review call must never be reported for this one.
        self.last_lesson = None
        row = self._live_row(db, user_id, annotation_id)
        self._check_version(row, version)
        self._check_transition(row, ACCEPTABLE, "accept")
        before = _snapshot(row)
        row.status = "accepted"
        return self._commit_change(db, row, "accepted", "human", before)

    def reject(
        self, db: Session, user_id: int, annotation_id: Any, version: Any, reason: Any = None
    ) -> dict[str, Any]:
        self.last_lesson = None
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
        instruction: ChatInstruction | None = None,
    ) -> dict[str, Any]:
        """Apply a human drag or resize: re-validate, snap, store the diff.

        ``points`` are ``[{time, price}]``; alternatively ``drawing`` is the
        dragged openalgo-charts drawing, of which only the anchors are read.
        A drag that changes nothing is not an edit and returns the
        annotation unchanged.

        ``instruction`` marks a chat revision: the same rules apply (actor
        human, the user asked for it), the instruction text becomes the
        event's reason and the diff says ``via: chat``.
        """
        # Reset first: an edit that changes nothing captures nothing, and the
        # caller must not see the lesson of an earlier edit as this one's.
        self.last_lesson = None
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
        if len(raw) != len(before_points):
            raise ChartValidationError(f"{row.tool} needs exactly {len(before_points)} point(s)")
        # An anchor sent back exactly as stored was not moved: it is kept as
        # is, never re-snapped (the chart may not even have loaded its bar).
        # A vertical line has no price of its own, so its time alone counts.
        unchanged = {
            i: old
            for i, (old, new) in enumerate(zip(before_points, raw, strict=True))
            if new.time == int(old["time"])
            and (row.tool == "vline" or new.price == old.get("price"))
        }
        if len(unchanged) == len(before_points):
            return annotation_to_dict(row)
        tolerances = chart_settings.load_tolerances(db)
        moved = [p.time for i, p in enumerate(raw) if i not in unchanged]
        everything = [*moved, *(int(p["time"]) for p in before_points)]
        self._check_anchor_times(db, everything, row.timeframe, row.exchange, tolerances)
        # One contiguous window over the old and new anchors: the diff counts
        # the bars an anchor moved by, which needs every bar in between.
        pad = self._pad(db, row.timeframe, row.exchange)
        bars, _ = await self._bars(
            db,
            row.symbol,
            row.exchange,
            row.timeframe,
            min(everything) - pad,
            max(everything) + pad,
        )
        series = BarSeries(bars)
        tick = await self._tick(db, row.symbol, row.exchange, tolerances)
        snapped = snap_human_points(row.tool, points, series, tick, unchanged=unchanged)
        # An anchor the human did not move keeps its original provenance.
        new_points = [
            old if (old["time"], old["price"]) == (new["time"], new["price"]) else new
            for old, new in zip(before_points, snapped, strict=True)
        ]
        if new_points == before_points:
            return annotation_to_dict(row)
        diff = await self._diff(db, row, before_points, new_points, series, tolerances)
        reason = None
        if instruction is not None:
            diff["via"] = "chat"
            reason = _optional_text(instruction.text, "instruction", MAX_REASON, multiline=True)
            if instruction.restatement:
                diff["agent_restatement"] = _optional_text(
                    instruction.restatement, "restatement", MAX_REASON
                )
        before = _snapshot(row)
        row.points = new_points
        row.status = "edited"
        return self._commit_change(
            db, row, "edited", "human", before, instruction=instruction, diff=diff, reason=reason
        )

    async def confirm_prices(
        self,
        db: Session,
        user_id: int,
        annotation_id: Any,
        version: Any,
        indexes: Sequence[int] | None = None,
        *,
        evidence: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Confirm image-estimated prices against the bars: ``estimated_image`` to ``snapped``.

        The only path that ends an image estimate (an accept hides the label
        in the UI but keeps the provenance, so lessons can tell confirmed
        prices from estimates). A point is confirmed when its price lies
        within its anchor bar's low and high (a zone edge within the zone's
        span), give or take one tick; it is not moved. The event is an
        ``edited`` event by actor ``agent`` with ``diff.via == "confirm"``;
        the status is unchanged and it is not a correction, so lesson
        capture skips it.

        Returns ``{annotation, confirmed: [index], refused: [{index, reason,
        allowed}]}``.
        """
        self.last_lesson = None
        row = self._live_row(db, user_id, annotation_id)
        self._check_version(row, version)
        if row.status == "rejected":
            raise InvalidTransitionError(
                "cannot confirm a rejected drawing", current=annotation_to_dict(row)
            )
        points = [dict(p) for p in row.points or []]
        estimated = [i for i, p in enumerate(points) if p.get("price_source") == "estimated_image"]
        if indexes is None:
            selected = estimated
        else:
            bad = [i for i in indexes if not isinstance(i, int) or not 0 <= i < len(points)]
            if bad:
                raise ChartValidationError(
                    f"point indexes must be between 0 and {len(points) - 1}",
                    hints={"points": len(points)},
                )
            selected = [i for i in dict.fromkeys(indexes) if i in estimated]
        if not selected:
            raise ChartValidationError(
                "no selected point of this drawing is an image estimate",
                hints={"estimated_points": estimated},
            )
        times = [int(p["time"]) for p in points]
        pad = self._pad(db, row.timeframe, row.exchange)
        bars, _ = await self._bars(
            db, row.symbol, row.exchange, row.timeframe, min(times) - pad, max(times) + pad
        )
        series = BarSeries(bars)
        tolerances = chart_settings.load_tolerances(db)
        tick = await self._tick(db, row.symbol, row.exchange, tolerances)
        indexes_of = [series.index_of(t) for t in times]
        confirmed: list[int] = []
        refused: list[dict[str, Any]] = []
        for i in selected:
            index = indexes_of[i]
            if index is None:
                refused.append({"index": i, "reason": "its time is not a loaded bar"})
                continue
            if row.tool == "zone" and None not in indexes_of:
                low, high = series.span(int(indexes_of[0] or 0), int(indexes_of[1] or 0))
            else:
                bar = series.bar(index)
                low, high = float(bar["low"]), float(bar["high"])
            price = float(points[i]["price"])
            if low - tick <= price <= high + tick:
                confirmed.append(i)
            else:
                refused.append(
                    {
                        "index": i,
                        "reason": f"price {price} is outside the bar range {low} to {high}",
                        "allowed": [low, high],
                    }
                )
        if not confirmed:
            return {"annotation": annotation_to_dict(row), "confirmed": [], "refused": refused}
        before = _snapshot(row)
        for i in confirmed:
            points[i]["price_source"] = "snapped"
        row.points = points
        cited = ", ".join(evidence[:10])
        reason = "prices confirmed against the bars" + (f" ({cited})" if cited else "")
        result = self._commit_change(
            db,
            row,
            "edited",
            "agent",
            before,
            diff={"via": "confirm", "confirmed_points": confirmed, "timeframe": row.timeframe},
            reason=reason,
        )
        return {"annotation": result, "confirmed": confirmed, "refused": refused}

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
