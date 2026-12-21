"""Image tools: read an attachment's metadata, store and recall the agent's
reading of it, and map that reading onto the real chart.

No tool here calls a model. The Analyst sees an attached image in its own
turn (only when the chosen model has vision) and then:

1. ``record_image_markings`` stores its structured reading (levels, zones,
   trendlines, labels, arrows with estimated prices and times and a
   confidence). It is refused for an image that was not shown to the model
   in this turn, so a blind model cannot invent a reading;
2. ``map_image_to_chart`` snaps those estimates to real bars and ticks and
   cross-checks them against the confirmed swings and ATR
   (app/services/attachments/mapping.py), returning drawing candidates
   with ``price_source: 'estimated_image'``;
3. the agent checks the candidates with the data tools and proposes them
   with ``draw_annotations`` (candidate prices stay labelled
   ``estimated_image`` there unless a data result confirms them), and
   ``confirm_annotation_prices`` later marks checked prices ``snapped``.

``get_attachment`` returns metadata and the caption, ``describe_image`` the
stored reading. File paths never reach the model.

All four results are "action" results (app/agents/tool_kinds.py): their
prices are the model's own estimates, so they can never verify a fact or
serve as a drawing's evidence.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from app.agents.env import ToolEnv, ToolError, ToolOutput
from app.agents.tools.common import bars_window, now, target
from app.db.models import Attachment, ChatMessage, ImageReading
from app.services.attachments.mapping import (
    MapInputs,
    MappingError,
    SwingPoint,
    map_markings,
    marking_times,
    window_of,
)
from app.services.attachments.validate import UploadError

logger = logging.getLogger(__name__)

MAX_MARKINGS = 30
# Bars loaded on each side of the estimated times, so a date a little off
# still snaps to a bar and the cross-check sees the swings around it.
PAD_BARS = 30
# Window when the reading has no time at all (a level read off the price axis).
DEFAULT_BARS = 250
TimeValue = str | int


class Marking(BaseModel):
    """One thing the model saw in the image."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["level", "zone", "trendline", "label", "arrow"] = Field(
        description="level (horizontal line), zone (price band over a time span), trendline, "
        "label (text on the chart) or arrow."
    )
    label: str | None = Field(default=None, max_length=120, description="Text written next to it.")
    price_est: float | None = Field(
        default=None, gt=0, description="Estimated price (a level, a label's position)."
    )
    price_range_est: list[float] | None = Field(
        default=None,
        min_length=2,
        max_length=2,
        description="[low, high] of a zone, or [price at start, price at end] of a trendline.",
    )
    time_est: TimeValue | None = Field(
        default=None,
        description="Estimated date or date-time in IST (YYYY-MM-DD or YYYY-MM-DD HH:MM), "
        "or UTC epoch seconds.",
    )
    time_range_est: list[TimeValue] | None = Field(
        default=None,
        min_length=2,
        max_length=2,
        description="[start, end] dates of a zone or a trendline (same formats as time_est).",
    )
    confidence: Literal["low", "medium", "high"] = Field(
        default="medium", description="How sure you are of this reading."
    )
    notes: str | None = Field(default=None, max_length=500, description="Anything unclear.")

    @model_validator(mode="after")
    def _shape(self) -> Marking:
        if any(p <= 0 for p in self.price_range_est or []):
            raise ValueError("prices must be positive")
        if self.kind == "level" and self.price_est is None and self.price_range_est is None:
            raise ValueError("a level needs price_est")
        if self.kind == "zone" and self.price_range_est is None:
            raise ValueError("a zone needs price_range_est [low, high]")
        if self.kind == "trendline" and (
            self.price_range_est is None or self.time_range_est is None
        ):
            raise ValueError("a trendline needs time_range_est and price_range_est")
        return self


def _service(env: ToolEnv) -> Any:
    if env.attachment_service is None:
        raise ToolError("image attachments are not available in this chat")
    return env.attachment_service


def _owned(env: ToolEnv, attachment_id: str) -> Attachment:
    try:
        row: Attachment = _service(env).get_owned(env.db, env.user_id, attachment_id)
    except UploadError:
        raise ToolError(
            f"attachment {attachment_id!r} not found",
            hints={"attachments_this_turn": list(env.attachment_ids)},
        ) from None
    return row


def _latest_reading(env: ToolEnv, attachment_id: str) -> ImageReading | None:
    return env.db.scalars(
        select(ImageReading)
        .where(ImageReading.attachment_id == attachment_id)
        .order_by(ImageReading.id.desc())
        .limit(1)
    ).first()


def _reading_dict(row: ImageReading) -> dict[str, Any]:
    return {
        "reading_id": row.id,
        "markings": row.markings,
        "summary": row.summary,
        "model": row.model,
        "message_id": row.message_id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def _seen_this_turn(env: ToolEnv, attachment_id: str) -> bool:
    return env.attachments_sent and attachment_id in env.attachment_ids


async def get_attachment(env: ToolEnv, attachment_id: str) -> ToolOutput:
    """Metadata of an image the user attached: size, caption and the chart it is linked to.

    Args:
        attachment_id: The attachment id listed in the context.
    """
    from app.services.attachments.service import model_view

    row = _owned(env, attachment_id)
    data = {
        **model_view(row),
        "shown_to_you_this_turn": _seen_this_turn(env, row.id),
        "has_reading": _latest_reading(env, row.id) is not None,
    }
    return ToolOutput(data, summary=f"attachment {row.id[:8]}: {row.width}x{row.height}")


async def describe_image(env: ToolEnv, attachment_id: str) -> ToolOutput:
    """The stored structured reading of an image (what record_image_markings saved).

    Args:
        attachment_id: The attachment id.
    """
    row = _owned(env, attachment_id)
    reading = _latest_reading(env, row.id)
    data = {
        "attachment_id": row.id,
        "caption": row.caption,
        "reading": _reading_dict(reading) if reading is not None else None,
    }
    if reading is None:
        data["note"] = "no reading was recorded for this image yet"
        return ToolOutput(data, summary="no reading yet")
    count = len(reading.markings or [])
    return ToolOutput(data, summary=f"{count} marking(s) recorded")


async def record_image_markings(
    env: ToolEnv,
    attachment_id: str,
    markings: list[Marking],
    summary: str | None = None,
) -> ToolOutput:
    """Store what you see in an attached image: levels, zones, trendlines, labels, arrows.

    Record rough estimates read from the image (prices from the price axis,
    dates from the time axis) with a confidence; exact prices come later
    from map_image_to_chart and the data tools. Only for an image attached
    to this message and shown to you.

    Args:
        attachment_id: The attachment id.
        markings: One entry per marking you see (at most 30).
        summary: One or two sentences on what the image shows.
    """
    row = _owned(env, attachment_id)
    if not _seen_this_turn(env, row.id):
        shown = list(env.attachment_ids) if env.attachments_sent else []
        raise ToolError(
            "only an image attached to this message and shown to you can be read; this one "
            "was not shown to you in this turn, so do not describe it",
            hints={"attachments_shown_this_turn": shown},
        )
    if len(markings) > MAX_MARKINGS:
        raise ToolError(f"at most {MAX_MARKINGS} markings per image")
    stored = [m.model_dump(exclude_none=True) for m in markings]
    for index, marking in enumerate(stored):
        try:
            marking_times(marking)
        except MappingError as exc:
            raise ToolError(f"marking {index}: {exc}") from None
    message_id = env.message_id if env.db.get(ChatMessage, env.message_id) is not None else None
    reading = ImageReading(
        attachment_id=row.id,
        message_id=message_id,
        markings=stored,
        summary=(summary or "").strip()[:2000] or None,
        model=env.model_label or None,
    )
    env.db.add(reading)
    env.db.commit()
    _refresh_lessons(env, row.id)
    return ToolOutput(
        {"reading_id": reading.id, "attachment_id": row.id, "markings": stored},
        summary=f"{len(stored)} marking(s) recorded for attachment {row.id[:8]}",
        notes=["next: map_image_to_chart to snap these estimates to real bars and ticks"],
    )


def _refresh_lessons(env: ToolEnv, attachment_id: str) -> None:
    """Point every open lesson holding this image at the new reading; never fails the tool.

    The image may belong to an earlier turn, or to a lesson a later drag
    captured, which the current turn's capture would not touch.
    """
    from app.services.lessons import capture

    try:
        results = capture.refresh_readings_for_attachment(env.db, env.user_id, attachment_id)
    except Exception:
        logger.exception("Lesson readings could not be refreshed for an attachment")
        env.db.rollback()
        return
    for result in results:
        env.emit("lesson", result.event())


async def map_image_to_chart(
    env: ToolEnv,
    attachment_id: str,
    symbol: str | None = None,
    exchange: str | None = None,
    timeframe: str | None = None,
) -> ToolOutput:
    """Map your recorded reading of an image onto the real chart.

    Snaps each estimated time to a real bar and each price to the tick
    within the bar's range, cross-checks every price against the nearest
    confirmed swing (distance in price, percent and ATR), and returns
    drawing candidates (price_source estimated_image) to verify with the
    data tools and then propose with draw_annotations.

    Args:
        attachment_id: The attachment id (call record_image_markings first).
        symbol: Symbol the image shows; defaults to the image's link, then the chart's.
        exchange: Exchange code; defaults to the image's link, then the chart's.
        timeframe: Timeframe the image shows; defaults to the image's link, then the chart's.
    """
    row = _owned(env, attachment_id)
    reading = _latest_reading(env, row.id)
    if reading is None:
        raise ToolError("no reading for this image yet: call record_image_markings first")
    markings = list(reading.markings or [])
    if not markings:
        raise ToolError("the recorded reading has no markings to map")
    # An explicit symbol wins; otherwise the image's own link, then the chart.
    if symbol:
        wanted = (symbol, exchange)
    elif row.symbol:
        wanted = (row.symbol, exchange or row.exchange)
    else:
        wanted = (None, exchange)
    sym, ex, tf = target(env, wanted[0], wanted[1], timeframe or row.timeframe)
    inputs, window = await _inputs(env, row, markings, sym, ex, tf)
    try:
        candidates, failed = map_markings(markings, inputs)
    except MappingError as exc:
        raise ToolError(str(exc)) from None
    from app.agents.tools.chart import price_key

    for found in candidates:
        for point in (found.get("candidate") or {}).get("points") or []:
            if point.get("price") is not None:
                env.image_candidates.add(price_key(point["time"], point["price"]))
    data = {
        "attachment_id": row.id,
        "reading_id": reading.id,
        "symbol": sym,
        "exchange": ex,
        "timeframe": tf,
        "tick": inputs.tick,
        "bars": {"from": window[0], "to": window[1], "count": len(inputs.bars)},
        "price_source": "estimated_image",
        "candidates": candidates,
        "failed": failed,
    }
    notes = [
        "candidate prices are estimates from the image: check them with get_ohlcv or "
        "detect_swings, then propose the candidate items with draw_annotations "
        "(keep price_source estimated_image for prices you did not confirm)"
    ]
    if any(c.get("adjusted") for c in candidates):
        notes.append("some prices were moved into the anchor bar's range: say so to the user")
    return ToolOutput(
        data,
        summary=f"{len(candidates)} candidate(s), {len(failed)} not mapped on {sym} {tf}",
        notes=notes,
    )


async def _inputs(
    env: ToolEnv,
    row: Attachment,
    markings: list[dict[str, Any]],
    symbol: str,
    exchange: str,
    timeframe: str,
) -> tuple[MapInputs, tuple[int, int]]:
    """Bars with ATR, confirmed swings, tick and tolerances for the reading's window."""
    from app.services.analysis.confirmed import confirmed_swings
    from app.services.analysis.loader import (
        AnalysisDataError,
        AnalysisDeps,
        effective_prefs,
        load_series,
    )
    from app.services.analysis.prefs import get_analysis_prefs
    from app.services.chart import chart_settings

    span = window_of(markings)
    if span is None and row.range_from is not None and row.range_to is not None:
        span = (row.range_from, row.range_to)
    if span is None:
        start, end = bars_window(env, timeframe, exchange, DEFAULT_BARS)
    else:
        pad_from, _ = bars_window(env, timeframe, exchange, PAD_BARS, to_ts=span[0])
        pad = span[0] - pad_from
        start, end = pad_from, min(span[1] + pad, int(now(env).timestamp()))
        end = max(end, start + 1)
    prefs = get_analysis_prefs(env.db)
    deps = (
        AnalysisDeps(ohlcv=env.ohlcv, indicators=env.indicators, clock=env.clock)
        if env.clock is not None
        else AnalysisDeps(ohlcv=env.ohlcv, indicators=env.indicators)
    )
    try:
        series = await load_series(
            env.db,
            deps,
            symbol,
            exchange,
            timeframe,
            prefs,
            from_ts=start,
            to_ts=end,
            want_adx=False,
        )
    except AnalysisDataError as exc:
        raise ToolError(str(exc), hints={"error_type": exc.error_type}) from exc
    used = effective_prefs(prefs, series)
    swings = [
        SwingPoint(s.time, float(s.price), s.kind, s.label) for s in confirmed_swings(series, used)
    ]
    tolerances = chart_settings.load_tolerances(env.db)
    tick = await _tick(env, series.symbol, series.exchange, tolerances)
    inputs = MapInputs(
        bars=series.bars,
        atr=series.atr,
        swings=swings,
        tick=tick,
        tolerances=tolerances,
        image_ref=row.id[:8],
    )
    return inputs, (series.bars[0]["time"], series.bars[-1]["time"])


async def _tick(env: ToolEnv, symbol: str, exchange: str, tolerances: Any) -> float:
    """The instrument's tick size through the annotation service's symbol cache."""
    lookup = getattr(env.annotations, "_tick", None)
    if lookup is None:
        return float(tolerances.default_tick_size)
    try:
        return float(await lookup(env.db, symbol, exchange, tolerances))
    except Exception:
        return float(tolerances.default_tick_size)


TOOLS = (get_attachment, describe_image, record_image_markings, map_image_to_chart)
