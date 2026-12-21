"""Replay testing: run a skill version against past lessons and report the pass rate.

Replay is deterministic and needs no model. For every lesson that matches
the skill's triggers:

1. the lesson's context is rebuilt from what was stored when it was
   captured: symbol, exchange and timeframe, the chart state snapshot and
   its ``as_of`` (the time the Analyst's answer was built on), and the bars
   up to that time read straight from the OHLCV cache. Replay never calls
   OpenAlgo: when the cache does not hold the bars the lesson is skipped
   with a reason, and the user can open the chart to fill the cache. The
   window is the one the Analyst's own analysis call used, as its stored
   tool result recorded it (first bar and number of final bars, per
   timeframe): balance zones depend on where the window starts, so a
   different window would judge the window, not the skill. Without such a
   record (or when the skill sets ``analysis_bars`` itself) the window is
   ``analysis_bars`` bars ending at ``as_of``;
2. the analysis tools (app/services/analysis: swings and balance zones on
   confirmed bars, with ATR from the SDK as the Analyst gets it) run with
   the saved analysis preferences overlaid with the skill's tool
   parameters, producing candidate zones, swing levels and trend lines;
3. the candidates are compared with the user's final geometry from the
   lesson (the last accept, edit, chat revision or reject of each drawing)
   by app/services/skills/replay_geometry.py: price edges within a
   tolerance in ATR units, times within N bars, partial credit recorded;
   rejected drawings pass when the skill does not produce them, and a
   rejected zone also fails when the skill's balance rule (touches,
   containment, minimum bars) would accept that very zone, so a looser rule
   cannot pass lessons that a stricter one passes only by luck of geometry.

The pass rate is passed lessons over evaluated lessons (matched minus
skipped). Tolerances come from the ``replay_tolerance`` app setting
(``{"price_atr": 0.5, "time_bars": 2}`` by default). Each lesson result
carries a hash of its inputs (bars, drawings, parameters, tolerance) and
the run a fingerprint of all of them, so two runs over the same inputs can
be shown to agree; nothing in a result depends on the clock.

:func:`replay` is the engine (it reads the database but writes nothing);
:func:`run_test` stores a ``skill_test_runs`` row for a stored skill
version. It is compared with a baseline: the skill's current approved
version (else the nearest earlier version approved once), replayed in the
same call on the same lessons with the same tolerance and saved prefs. The
baseline's number goes in ``previous_pass_rate`` and what it was (version,
role, tolerance) in ``tolerance.baseline``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal, Protocol

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.lesson import Lesson, LessonItem
from app.services.analysis.models import is_intraday_bars
from app.services.analysis.prefs import AnalysisPrefs, apply_overrides, get_analysis_prefs
from app.services.skills.replay_geometry import (
    Candidate,
    Frame,
    Target,
    Tolerance,
    evaluate,
    level_candidates,
    line_candidates,
    target_from_drawing,
    zone_candidates,
)

logger = logging.getLogger(__name__)

TOLERANCE_KEY: Final = "replay_tolerance"
DEFAULT_TOLERANCE: Final = Tolerance()
MAX_PRICE_ATR: Final = 5.0
MAX_TIME_BARS: Final = 50
# A window shorter than this cannot carry pivots, zones and a settled ATR.
MIN_BARS: Final = 30
# The newest matching lessons replayed in one run (each one reads its bars once).
MAX_LESSONS: Final = 200
# How many lessons one run reads at most while looking for matches, and per page.
MAX_SCANNED: Final = 5000
SCAN_PAGE: Final = 250
MAX_TARGETS_PER_LESSON: Final = 20
# ATR warm-up in periods, as the indicator service loads it before the window
# (app/data/indicator_meta.json, atr "period * 6"): the Analyst's ATR at the
# first bars of its window was settled, so replay's must be too, or zones
# near the window start differ.
ATR_WARMUP_PERIODS: Final = 6
# The cache's newest bar may sit this many bar spacings (or days) before the
# lesson time before the window counts as stale (holidays, weekends).
STALE_SPACINGS: Final = 5
STALE_MIN_SECONDS: Final = 4 * 86_400
DECISIVE_ITEMS: Final[frozenset[str]] = frozenset({"accept", "reject", "edit", "chat_revision"})
# Which drawing kinds a skill's task tags are about (app/services/learning/scope.py).
TAG_KINDS: Final[dict[str, frozenset[str]]] = {
    "balance_zone": frozenset({"zone"}),
    "zone": frozenset({"zone", "level"}),
    "support_resistance": frozenset({"level"}),
    "swing": frozenset({"level", "trendline"}),
    "trend": frozenset({"trendline"}),
}
KIND_TAGS: Final[dict[str, tuple[str, ...]]] = {
    "zone": ("balance_zone", "zone"),
    "level": ("swing", "support_resistance"),
    "trendline": ("trend", "swing"),
}
# Friendlier parameter names a skill may use (the same as preference changes).
PARAM_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "pivot_strength": ("pivot_left", "pivot_right"),
    "balance_touches": ("balance_min_touches",),
    "balance_tolerance_atr": ("balance_touch_tolerance_atr",),
    "balance_tolerance_pct": ("balance_touch_tolerance_pct",),
    "indicators": ("preferred_indicators",),
    "stack": ("topdown_stack",),
}
RESULT_DIGITS: Final = 4

LessonStatus = Literal["passed", "failed", "skipped"]


class ReplayError(ValueError):
    """Replay cannot run (unknown version, invalid parameters). The message is user-facing."""


class ReplayBusyError(ReplayError):
    """Another replay holds :data:`REPLAY_LOCK`."""


# One replay at a time, whoever starts it (the Skills page's Test button or
# the Skill-builder's run_replay tool): each reads every matching lesson's
# bars, and two at once would only compete for the same SQLite file and
# could store two overlapping runs of the same version.
REPLAY_LOCK: Final = threading.Lock()


# Inputs.


@dataclass(frozen=True, slots=True)
class ReplaySubject:
    """What is replayed: a skill version's triggers and tool parameters."""

    triggers: Mapping[str, Any]
    tool_params: Mapping[str, Any]
    skill_version_id: Any = None


def load_tolerance(db: Session) -> Tolerance:
    """The saved ``replay_tolerance`` setting, or the defaults when absent or invalid."""
    from app.db.repositories import settings as settings_repo

    raw = settings_repo.get_value(db, TOLERANCE_KEY)
    if not isinstance(raw, Mapping):
        return DEFAULT_TOLERANCE
    try:
        price = float(raw.get("price_atr", raw.get("atr", DEFAULT_TOLERANCE.price_atr)))
        bars = int(raw.get("time_bars", raw.get("bars", DEFAULT_TOLERANCE.time_bars)))
    except (TypeError, ValueError):
        logger.warning("Stored setting %s is invalid; using the defaults", TOLERANCE_KEY)
        return DEFAULT_TOLERANCE
    if not (0 < price <= MAX_PRICE_ATR and 0 <= bars <= MAX_TIME_BARS) or math.isnan(price):
        logger.warning("Stored setting %s is out of bounds; using the defaults", TOLERANCE_KEY)
        return DEFAULT_TOLERANCE
    return Tolerance(price_atr=price, time_bars=bars)


def parse_tolerance(raw: Any) -> Tolerance:
    """A tolerance from user input; raises ReplayError (strict, unlike load_tolerance)."""
    if not isinstance(raw, Mapping):
        raise ReplayError("tolerance must be an object with price_atr and time_bars")
    unknown = set(raw) - {"price_atr", "time_bars", "atr", "bars"}
    if unknown:
        raise ReplayError(f"unknown tolerance field: {sorted(unknown)[0]}")
    price_raw = raw.get("price_atr", raw.get("atr", DEFAULT_TOLERANCE.price_atr))
    bars_raw = raw.get("time_bars", raw.get("bars", DEFAULT_TOLERANCE.time_bars))
    if isinstance(price_raw, bool) or not isinstance(price_raw, int | float):
        raise ReplayError("price_atr must be a number")
    if isinstance(bars_raw, bool) or not isinstance(bars_raw, int):
        raise ReplayError("time_bars must be a whole number")
    price = float(price_raw)
    if math.isnan(price) or not 0 < price <= MAX_PRICE_ATR:
        raise ReplayError(f"price_atr must be above 0 and at most {MAX_PRICE_ATR:g}")
    if not 0 <= bars_raw <= MAX_TIME_BARS:
        raise ReplayError(f"time_bars must be from 0 to {MAX_TIME_BARS}")
    return Tolerance(price_atr=price, time_bars=int(bars_raw))


def save_tolerance(db: Session, raw: Any) -> Tolerance:
    """Validate and store the ``replay_tolerance`` setting. Commits; raises ReplayError.

    Later test runs use it; earlier runs keep the tolerance they were judged
    with (stored on each run), so old pass rates stay explainable.
    """
    from app.db.repositories import settings as settings_repo

    tol = parse_tolerance(raw)
    settings_repo.set_value(db, TOLERANCE_KEY, tol.to_dict())
    db.commit()
    return tol


def analysis_overrides(tool_params: Mapping[str, Any] | None) -> dict[str, Any]:
    """The analysis_prefs fields a skill's tool parameters set.

    Parameters may be flat (``{"balance_min_touches": 3}``) or grouped per
    tool (``{"detect_balance_zones": {"balance_min_touches": 3}}``); aliases
    such as ``pivot_strength`` are expanded. Keys that are not analysis
    preferences (``timeframes``, indicator lists) do not change geometry
    and are left out.
    """
    fields = AnalysisPrefs.model_fields
    out: dict[str, Any] = {}

    def add(name: Any, value: Any) -> None:
        key = str(name).strip()
        for target in PARAM_ALIASES.get(key, (key,)):
            if target in fields:
                out[target] = value

    for name, value in (tool_params or {}).items():
        if isinstance(value, Mapping) and str(name) not in fields:
            for inner, inner_value in value.items():
                add(inner, inner_value)
        else:
            add(name, value)
    return out


def replay_prefs(db: Session, tool_params: Mapping[str, Any] | None) -> AnalysisPrefs:
    """Saved prefs with the skill's parameters applied. Raises ReplayError when invalid.

    The same merge as a live call (resolve_prefs): a skill that sets
    balance_min_touches without per-timeframe counts holds on every
    timeframe, so a saved balance_min_touches_by_tf cannot mask it and
    versions that differ only in their touch count replay differently.
    """
    overrides = analysis_overrides(tool_params)
    saved = get_analysis_prefs(db)
    if not overrides:
        return saved
    try:
        return apply_overrides(saved, overrides)
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", ())) or "tool_params"
        message = first.get("msg", "invalid")
        raise ReplayError(f"invalid tool parameter {where}: {message}") from None


def trigger_scope(triggers: Mapping[str, Any] | None) -> dict[str, list[str]]:
    """The symbol, exchange, timeframe and task tag parts of the triggers (lenient)."""
    from app.services.learning.scope import SCOPE_KEYS, stored_scope

    raw = dict(triggers or {})
    wanted = {*SCOPE_KEYS, "symbol", "exchange", "timeframe", "task_tag", "tags"}
    return stored_scope({k: v for k, v in raw.items() if k in wanted})


def kinds_for(scope: Mapping[str, Any]) -> frozenset[str]:
    """Drawing kinds a skill is judged on: by its task tags, or every kind without tags."""
    from app.services.learning.scope import expand_tags

    tags = list(scope.get("task_tags") or [])
    if not tags:
        return frozenset({"zone", "level", "trendline"})
    kinds: set[str] = set()
    for tag in expand_tags(tags):
        kinds.update(TAG_KINDS.get(tag, ()))
    return frozenset(kinds)


# Lesson context.


@dataclass(frozen=True, slots=True)
class LessonCase:
    """One lesson as replay sees it."""

    lesson_id: str
    title: str
    symbol: str | None
    exchange: str | None
    timeframe: str | None
    as_of: int
    targets: tuple[Target, ...]
    created: float = 0.0
    # Timeframe code -> analysis tool -> the window that call used.
    windows: Mapping[str, Mapping[str, RecordedWindow]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RecordedWindow:
    """The window of one stored analysis tool result: its first bar and its final bars."""

    from_ts: int
    bars: int

    def to_dict(self) -> dict[str, int]:
        return {"from": self.from_ts, "bars": self.bars}


# Which analysis tool's window replays which drawing kind, best first.
WINDOW_TOOLS: Final[dict[str, tuple[str, ...]]] = {
    "zone": ("detect_balance_zones", "analyze_structure"),
    "level": ("detect_swings", "classify_trend", "analyze_structure"),
    "trendline": ("detect_swings", "classify_trend", "analyze_structure"),
}
ANALYSIS_TOOLS: Final = frozenset(t for tools in WINDOW_TOOLS.values() for t in tools)


def recorded_window(data: Any) -> tuple[str, RecordedWindow] | None:
    """(timeframe code, window) from a stored analysis tool result, or None."""
    if not isinstance(data, Mapping):
        return None
    window = data.get("window")
    timeframe = data.get("timeframe")
    if not isinstance(window, Mapping) or not isinstance(timeframe, str) or not timeframe:
        return None
    start = window.get("from")
    count = window.get("confirmed_bars", window.get("bars"))
    if isinstance(start, bool) or not isinstance(start, int) or start <= 0:
        return None
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        return None
    return _timeframe_code(timeframe) or timeframe, RecordedWindow(start, count)


def load_windows(
    db: Session, message_ids: Iterable[str | None]
) -> dict[str, dict[str, dict[str, RecordedWindow]]]:
    """message id -> timeframe -> tool -> the window its analysis call used (the last one)."""
    from app.db.models.chat import ChatToolResult

    ids = sorted({m for m in message_ids if m})
    out: dict[str, dict[str, dict[str, RecordedWindow]]] = {}
    if not ids:
        return out
    rows = db.execute(
        select(ChatToolResult.message_id, ChatToolResult.tool, ChatToolResult.data)
        .where(
            ChatToolResult.message_id.in_(ids),
            ChatToolResult.tool.in_(sorted(ANALYSIS_TOOLS)),
            ChatToolResult.ok.is_(True),
        )
        .order_by(ChatToolResult.id)
    )
    for message_id, tool, data in rows:
        found = recorded_window(data)
        if found is None:
            continue
        timeframe, window = found
        out.setdefault(message_id, {}).setdefault(timeframe, {})[tool] = window
    return out


def _window_for(case: LessonCase, timeframe: str, kinds: Iterable[str]) -> RecordedWindow | None:
    by_tool = case.windows.get(_timeframe_code(timeframe) or timeframe) or {}
    for kind in sorted(set(kinds), key=lambda k: ("zone", "level", "trendline").index(k)):
        for tool in WINDOW_TOOLS.get(kind, ()):
            if tool in by_tool:
                return by_tool[tool]
    return None


def _epoch(value: Any) -> int | None:
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return int(moment.timestamp())
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return _epoch(parsed)
    if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
        return int(value)
    return None


def _sort_time(value: Any) -> float:
    if not isinstance(value, datetime):
        return 0.0
    return (value if value.tzinfo is not None else value.replace(tzinfo=UTC)).timestamp()


def lesson_time(lesson: Lesson) -> int:
    """When the Analyst's answer was built (the snapshot's ``as_of``), else the capture."""
    state = lesson.chart_state if isinstance(lesson.chart_state, Mapping) else {}
    return _epoch(state.get("as_of")) or _epoch(lesson.created_at) or 0


def final_targets(lesson: Lesson, items: Sequence[LessonItem]) -> list[Target]:
    """The user's final geometry per drawing: the last decisive item of each annotation.

    An accept keeps the drawing as it stood, an edit or chat revision keeps
    the changed geometry (the item's ``after``), a reject marks it as a
    drawing the user did not want (its geometry from ``before``).
    """
    last: dict[str, LessonItem] = {}
    for item in sorted(items, key=lambda i: i.id or 0):
        if item.kind not in DECISIVE_ITEMS or not item.annotation_id:
            continue
        last[item.annotation_id] = item
    out: list[Target] = []
    for annotation_id, item in last.items():
        after = item.after if isinstance(item.after, Mapping) else {}
        before = item.before if isinstance(item.before, Mapping) else {}
        rejected = item.kind == "reject" or after.get("status") == "rejected"
        if after.get("deleted") and not rejected:
            continue
        drawing = after if after.get("points") else before
        if not drawing:
            continue
        merged = {**before, **drawing}
        target = target_from_drawing(
            merged,
            "rejected" if rejected else "accepted",
            annotation_id=annotation_id,
            timeframe=str(merged.get("timeframe") or lesson.timeframe or "") or None,
        )
        if target is not None:
            out.append(target)
    return out[:MAX_TARGETS_PER_LESSON]


def lesson_case(
    lesson: Lesson,
    items: Sequence[LessonItem],
    windows: Mapping[str, Mapping[str, RecordedWindow]] | None = None,
) -> LessonCase:
    return LessonCase(
        lesson_id=lesson.id,
        title=lesson.title,
        symbol=lesson.symbol,
        exchange=lesson.exchange,
        timeframe=lesson.timeframe,
        as_of=lesson_time(lesson),
        targets=tuple(final_targets(lesson, items)),
        created=_sort_time(lesson.created_at),
        windows=dict(windows or {}),
    )


def _lesson_scope(case: LessonCase, targets: Iterable[Target]) -> dict[str, list[str]]:
    from app.services.learning.scope import stored_scope

    tags: set[str] = set()
    timeframes: set[str] = set()
    for target in targets:
        tags.update(KIND_TAGS[target.kind])
        frame = target.timeframe or case.timeframe
        if frame:
            timeframes.add(frame)
    return stored_scope(
        {
            "symbols": [case.symbol] if case.symbol else [],
            "exchanges": [case.exchange] if case.exchange else [],
            "timeframes": sorted(timeframes),
            "task_tags": sorted(tags),
        }
    )


# Bars.


@dataclass(frozen=True, slots=True)
class BarWindow:
    """Final bars up to the lesson time, oldest first.

    ``dropped`` counts bars or periods left out because the cache does not
    cover their range (they would carry a wrong high, low or close).
    """

    bars: list[dict[str, Any]]
    source: str
    dropped: int = 0


@dataclass(frozen=True, slots=True)
class Skip:
    """Why a lesson could not be replayed."""

    code: str
    text: str


class BarReader(Protocol):
    """Where replay gets bars; never a network source."""

    def read(
        self, db: Session, symbol: str, exchange: str, timeframe: str, to_ts: int, count: int
    ) -> BarWindow | Skip: ...


def _bar_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "time": int(row["ts"]),
        "open": float(row["open"]),
        "high": float(row["high"]),
        "low": float(row["low"]),
        "close": float(row["close"]),
        "volume": float(row.get("volume") or 0.0),
    }


def _uncovered(db: Session, key: Any, start: int, end: int) -> list[Any]:
    """Parts of [start, end] the cache has no coverage for (as OhlcvService computes them)."""
    from app.db.repositories import ohlcv as ohlcv_repo
    from app.services import ranges

    if start > end:
        return []
    covered = [(c.start_ts, c.end_ts) for c in ohlcv_repo.list_coverage(db, key)]
    return ranges.gaps(start, end, covered)


class CachedBars:
    """Bars from the OHLCV cache only (app/db/repositories/ohlcv.py), no OpenAlgo call.

    Broker intervals (D, 1h, 15m ...) are read as cached; W and M are built
    from cached D bars exactly as the OHLCV service builds them, including
    its coverage rule: a period whose D range the cache does not cover
    (a hole left by charts opened on separate ranges) was built from only
    some of its sessions, so it is dropped rather than replayed with a
    wrong high, low or close. For broker intervals only the bars after the
    newest coverage hole are kept, so the window is contiguous. Custom
    timeframes are built on request and never cached, so a lesson on one is
    skipped. The bar still forming at the lesson time is left out, as the
    analysis tools leave it out of swings and zones.
    """

    def read(
        self, db: Session, symbol: str, exchange: str, timeframe: str, to_ts: int, count: int
    ) -> BarWindow | Skip:
        from app.services.resample import RULES
        from app.services.timeframe_rules import TimeframeRuleError, parse_timeframe

        try:
            spec = parse_timeframe(timeframe)
        except TimeframeRuleError:
            return Skip("bad_timeframe", f"timeframe {timeframe!r} is not a timeframe code")
        if spec.code in RULES:
            return self._calendar(db, symbol, exchange, spec.code, to_ts, count)
        return self._broker(db, symbol, exchange, spec, to_ts, count)

    def _calendar(
        self, db: Session, symbol: str, exchange: str, code: str, to_ts: int, count: int
    ) -> BarWindow:
        from app.adapters.openalgo.exchanges import ist_date, ist_day_end, ist_day_start
        from app.db.repositories import ohlcv as ohlcv_repo
        from app.services import ranges
        from app.services.resample import FRIDAY, SUNDAY, period_end, period_start, resample_daily

        # Calendar days per period, not trading days: CRYPTO trades every day,
        # and a cut through the oldest period is handled below anyway.
        per_period = 7 if code == "W" else 31
        key = ohlcv_repo.SeriesKey(symbol, exchange, "D")
        limit = (count + 2) * per_period
        rows = ohlcv_repo.get_bars(db, key, None, to_ts, limit=limit, newest_first=True)
        daily = [ohlcv_repo.bars_as_dicts([r])[0] for r in reversed(rows)]
        if not daily:
            return BarWindow([], f"cache:D->{code}")
        today = ist_date(to_ts)
        built = resample_daily(
            [
                {
                    "ts": b["time"],
                    "open": b["open"],
                    "high": b["high"],
                    "low": b["low"],
                    "close": b["close"],
                    "volume": b.get("volume") or 0.0,
                    "oi": b.get("oi") or 0.0,
                }
                for b in daily
            ],
            code,  # type: ignore[arg-type]
            today=today,
            week_last_weekday=SUNDAY if exchange == "CRYPTO" else FRIDAY,
        )
        first_day = ist_date(daily[0]["time"])
        wide_from = ist_day_start(period_start(first_day, code))  # type: ignore[arg-type]
        uncovered = _uncovered(db, key, wide_from, ist_day_end(today))
        truncated = len(rows) >= limit
        kept: list[dict[str, Any]] = []
        dropped = 0
        for row in built:
            if not row["complete"]:
                continue
            p_first = period_start(ist_date(row["ts"]), code)  # type: ignore[arg-type]
            p_last = min(period_end(p_first, code), today)  # type: ignore[arg-type]
            window = (ist_day_start(p_first), ist_day_end(p_last))
            # The read limit may have cut the oldest period part-way: its
            # earlier sessions are in the cache but were not read.
            cut = truncated and p_first < first_day
            if cut or ranges.intersect(uncovered, window):
                dropped += 1
                continue
            kept.append(_bar_dict(row))
        return BarWindow(kept[-count:], f"cache:D->{code}", dropped)

    def _broker(
        self, db: Session, symbol: str, exchange: str, spec: Any, to_ts: int, count: int
    ) -> BarWindow:
        from app.db.repositories import ohlcv as ohlcv_repo

        key = ohlcv_repo.SeriesKey(symbol, exchange, spec.code)
        rows = ohlcv_repo.get_bars(db, key, None, to_ts, limit=count + 1, newest_first=True)
        if not rows:
            return BarWindow([], f"cache:{spec.code}")
        duration = spec.seconds if spec.is_intraday else 86_400 * spec.count
        bars = [
            {
                "time": int(r.ts),
                "open": float(r.open),
                "high": float(r.high),
                "low": float(r.low),
                "close": float(r.close),
                "volume": float(r.volume or 0.0),
            }
            for r in reversed(rows)
        ]
        if bars and bars[-1]["time"] + duration > to_ts:
            bars = bars[:-1]  # still forming at the lesson time
        dropped = 0
        if bars:
            # Keep the contiguous covered tail: bars before a coverage hole
            # belong to another, unrelated fetch of this series.
            holes = _uncovered(db, key, bars[0]["time"], bars[-1]["time"])
            if holes:
                cut = max(hole.end for hole in holes)
                kept = [b for b in bars if b["time"] > cut]
                dropped = len(bars) - len(kept)
                bars = kept
        return BarWindow(bars[-count:], f"cache:{spec.code}", dropped)


def _check_window(window: BarWindow, to_ts: int, timeframe: str) -> Skip | None:
    bars = window.bars
    if len(bars) < MIN_BARS:
        holes = (
            f" ({window.dropped} more left out where the cache has gaps)" if window.dropped else ""
        )
        return Skip(
            "missing_bars",
            f"only {len(bars)} cached {timeframe} bars before the lesson{holes} (at least "
            f"{MIN_BARS} needed); open this chart in the Workspace to fill the cache",
        )
    frame = Frame(tuple(b["time"] for b in bars), 1.0)
    allowed = max(STALE_SPACINGS * frame.spacing, STALE_MIN_SECONDS) + frame.spacing
    if to_ts - bars[-1]["time"] > allowed:
        return Skip(
            "stale_bars",
            f"the cached {timeframe} bars end well before the lesson time; open this chart in "
            "the Workspace to fill the cache",
        )
    return None


# Candidates.


def _atr_values(bars: Sequence[Mapping[str, Any]], period: int) -> list[float | None]:
    """ATR from the SDK (as the Analyst's tools get it), aligned with ``bars``."""
    import numpy as np

    from app.adapters.openalgo.indicators import library

    try:
        values = library().atr(
            np.asarray([b["high"] for b in bars], dtype="float64"),
            np.asarray([b["low"] for b in bars], dtype="float64"),
            np.asarray([b["close"] for b in bars], dtype="float64"),
            period,
        )
    except Exception:  # the SDK refuses short input; replay then uses the range proxy
        logger.debug("ATR could not be computed for replay", exc_info=True)
        return [None] * len(bars)
    out: list[float | None] = []
    for value in list(values)[: len(bars)]:
        number = float(value)
        out.append(number if math.isfinite(number) else None)
    return out + [None] * (len(bars) - len(out))


@dataclass(slots=True)
class Analysis:
    candidates: list[Candidate]
    atr: float
    atr_source: str
    # What the rule check needs: the prefs used (timeframe rules applied) and ATR per bar.
    prefs: AnalysisPrefs | None = None
    atr_values: list[float | None] | None = None


def candidates_for(
    bars: list[dict[str, Any]],
    prefs: AnalysisPrefs,
    kinds: Iterable[str],
    *,
    symbol: str,
    exchange: str,
    timeframe: str,
    atr: list[float | None] | None = None,
) -> Analysis:
    """Run the analysis tools on final bars and collect candidates of ``kinds``.

    ``atr`` is the ATR aligned with ``bars`` (computed with warm-up bars
    before them); without it the ATR is computed from ``bars`` alone.
    """
    from app.services.analysis.confirmed import confirmed_swings, confirmed_zones
    from app.services.analysis.loader import Series, effective_prefs

    series = Series(
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
        bars=bars,
        atr=list(atr)
        if atr is not None and len(atr) == len(bars)
        else _atr_values(bars, prefs.atr_period),
        adx={"adx": None, "plus_di": None, "minus_di": None},
        intraday=is_intraday_bars(bars),
        last_incomplete=False,
    )
    used = effective_prefs(prefs, series)
    wanted = set(kinds)
    candidates: list[Candidate] = []
    if wanted & {"level", "trendline"}:
        swings = confirmed_swings(series, used)
        if "level" in wanted:
            candidates.extend(level_candidates(swings))
        if "trendline" in wanted:
            candidates.extend(line_candidates(swings))
    if "zone" in wanted:
        candidates.extend(zone_candidates(confirmed_zones(series, used)))
    atr = series.last_atr
    if atr is not None and atr > 0:
        return Analysis(candidates, atr, "atr", used, list(series.atr))
    # No settled ATR (very short history): the mean bar range is the unit.
    ranges = [b["high"] - b["low"] for b in bars]
    proxy = sum(ranges) / len(ranges) if ranges else 0.0
    return Analysis(candidates, max(proxy, 1e-9), "mean_range", used, list(series.atr))


def zone_rule(bars: Sequence[Mapping[str, Any]], analysis: Analysis) -> Any:
    """The skill's balance rule as a check of one zone target (see replay_geometry)."""
    from app.services.analysis.balance import zone_rule_check

    prefs = analysis.prefs
    if prefs is None:
        return None
    atr = analysis.atr_values
    if prefs.balance_mode == "atr" and not any(v is not None for v in atr or []):
        atr = None
        prefs = prefs.model_copy(update={"balance_mode": "percent"})

    def check(target: Target) -> dict[str, Any]:
        (left, high), (right, low) = target.points
        return zone_rule_check(bars, prefs, atr, left, right, high, low)  # type: ignore[arg-type]

    return check


# Results.


@dataclass(slots=True)
class LessonResult:
    lesson_id: str
    title: str
    symbol: str | None
    exchange: str | None
    timeframe: str | None
    as_of: int
    status: LessonStatus
    score: float | None = None
    reason: str = ""
    skip_code: str | None = None
    bars: int = 0
    atr: float | None = None
    atr_source: str | None = None
    bar_source: str | None = None
    targets: list[dict[str, Any]] = field(default_factory=list)
    input_hash: str | None = None
    # Fewer bars than analysis_bars were cached: the window was shorter than
    # the one the Analyst used, so the result is flagged (not hidden).
    partial_window: bool = False
    bars_dropped: int = 0
    # "recorded": the window of the Analyst's own analysis call; "prefs": analysis_bars.
    window_source: str | None = None
    windows: dict[str, dict[str, int]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "lesson_id": self.lesson_id,
            "title": self.title,
            "symbol": self.symbol,
            "exchange": self.exchange,
            "timeframe": self.timeframe,
            "as_of": self.as_of,
            "status": self.status,
            "passed": self.status == "passed",
            "score": None if self.score is None else round(self.score, RESULT_DIGITS),
            "reason": self.reason,
            "skip_code": self.skip_code,
            "bars": self.bars,
            "atr": None if self.atr is None else round(self.atr, 6),
            "atr_source": self.atr_source,
            "bar_source": self.bar_source,
            # One entry per drawing judged: the target, matched or not, its
            # score and the closest candidate with every component.
            "details": self.targets,
            "input_hash": self.input_hash,
            "partial_window": self.partial_window,
            "bars_dropped": self.bars_dropped,
            "window_source": self.window_source,
            "windows": dict(self.windows),
        }


@dataclass(slots=True)
class ReplayReport:
    lessons_total: int
    lessons_matched: int
    lessons_passed: int
    lessons_skipped: int
    pass_rate: float | None
    mean_score: float | None
    tolerance: Tolerance
    params: dict[str, Any]
    results: list[LessonResult]
    fingerprint: str

    @property
    def evaluated(self) -> int:
        return self.lessons_matched - self.lessons_skipped

    def results_json(self) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self.results]

    def tolerance_json(self) -> dict[str, Any]:
        """What the run was judged by: the tolerance, the parameters and the fingerprint."""
        return {
            **self.tolerance.to_dict(),
            # Short spellings too, as the skill_test_runs column documents them.
            "atr": self.tolerance.price_atr,
            "bars": self.tolerance.time_bars,
            "params": self.params,
            "mean_score": self.mean_score,
            "fingerprint": self.fingerprint,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "lessons_total": self.lessons_total,
            "lessons_matched": self.lessons_matched,
            "lessons_passed": self.lessons_passed,
            "lessons_skipped": self.lessons_skipped,
            "pass_rate": self.pass_rate,
            "mean_score": self.mean_score,
            "tolerance": self.tolerance_json(),
            "results": self.results_json(),
        }


def _hash(payload: Any) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _replay_one(
    db: Session,
    case: LessonCase,
    targets: Sequence[Target],
    prefs: AnalysisPrefs,
    params: Mapping[str, Any],
    tol: Tolerance,
    reader: BarReader,
    recorded: bool = True,
) -> LessonResult:
    """Replay one lesson. ``recorded``: use the window the Analyst's call used, when stored."""
    base = LessonResult(
        lesson_id=case.lesson_id,
        title=case.title,
        symbol=case.symbol,
        exchange=case.exchange,
        timeframe=case.timeframe,
        as_of=case.as_of,
        status="skipped",
    )
    if not case.symbol or not case.exchange or not case.as_of:
        base.skip_code, base.reason = "no_context", "the lesson has no symbol, exchange or time"
        return base
    by_tf: dict[str, list[Target]] = {}
    for target in targets:
        by_tf.setdefault(target.timeframe or case.timeframe or "", []).append(target)
    scored: list[dict[str, Any]] = []
    hashes: list[str] = []
    total_bars = 0
    unit: tuple[float, str] | None = None
    source: str | None = None
    for timeframe in sorted(by_tf):
        if not timeframe:
            base.skip_code, base.reason = "no_context", "the lesson has no timeframe"
            return base
        group = by_tf[timeframe]
        hint = _window_for(case, timeframe, {t.kind for t in group}) if recorded else None
        count = hint.bars if hint is not None else prefs.analysis_bars
        warm = ATR_WARMUP_PERIODS * prefs.atr_period
        read = reader.read(db, case.symbol, case.exchange, timeframe, case.as_of, count + warm)
        if isinstance(read, Skip):
            base.skip_code, base.reason = read.code, read.text
            return base
        # The same first bar as the Analyst's call (the read already ends where it did).
        inside = [b for b in read.bars if hint is None or b["time"] >= hint.from_ts][-count:]
        window = BarWindow(inside, read.source, read.dropped)
        # ATR over the warm-up bars too, then cut to the window.
        atr_all = _atr_values(read.bars, prefs.atr_period) if inside else []
        atr = atr_all[len(read.bars) - len(inside) :] if inside else None
        if hint is not None:
            base.windows[timeframe] = hint.to_dict()
        base.window_source = (
            "recorded" if hint is not None and base.window_source in (None, "recorded") else "prefs"
        )
        problem = _check_window(window, case.as_of, timeframe)
        if problem is not None:
            base.skip_code, base.reason = problem.code, problem.text
            base.bars = len(window.bars)
            return base
        if len(window.bars) < count:
            base.partial_window = True
        base.bars_dropped += window.dropped
        analysis = candidates_for(
            window.bars,
            prefs,
            {t.kind for t in group},
            symbol=case.symbol,
            exchange=case.exchange,
            timeframe=timeframe,
            atr=atr,
        )
        frame = Frame(tuple(b["time"] for b in window.bars), analysis.atr)
        rule = zone_rule(window.bars, analysis) if any(t.kind == "zone" for t in group) else None
        scored.extend(r.to_dict() for r in evaluate(group, analysis.candidates, frame, tol, rule))
        total_bars += len(window.bars)
        unit = unit or (analysis.atr, analysis.atr_source)
        source = source or window.source
        hashes.append(
            _hash(
                {
                    "timeframe": timeframe,
                    "bars": [
                        [b["time"], b["open"], b["high"], b["low"], b["close"]] for b in window.bars
                    ],
                    "targets": [t.to_dict() for t in group],
                }
            )
        )
    passed = all(t["passed"] for t in scored)
    base.status = "passed" if passed else "failed"
    base.score = sum(t["score"] for t in scored) / len(scored) if scored else 0.0
    base.reason = (
        "every drawing matched"
        if passed
        else f"{sum(1 for t in scored if not t['passed'])} of {len(scored)} drawings did not match"
    )

    base.targets = scored
    base.bars = total_bars
    if unit is not None:
        base.atr, base.atr_source = unit
    base.bar_source = source
    base.input_hash = _hash({"windows": hashes, "params": dict(params), "tolerance": tol.to_dict()})
    return base


def _timeframe_code(value: str | None) -> str | None:
    """A target's timeframe in the scope vocabulary (``1H`` -> ``1h``), or None."""
    from app.services.learning.scope import stored_scope

    if not value:
        return None
    codes = stored_scope({"timeframes": [value]})["timeframes"]
    return codes[0] if codes else None


def _in_scope_targets(
    case: LessonCase, targets: Iterable[Target], scope: Mapping[str, Any]
) -> list[Target]:
    """The targets on a timeframe the skill's triggers name (all of them when none is named).

    One lesson can hold drawings of several timeframes (one top-down
    answer), and each is judged with the skill's parameters only where the
    skill applies; a D zone is not a W skill's business.
    """
    wanted = set(scope.get("timeframes") or [])
    if not wanted:
        return list(targets)
    return [t for t in targets if _timeframe_code(t.timeframe or case.timeframe) in wanted]


def select_cases(
    db: Session,
    triggers: Mapping[str, Any] | None,
    *,
    user_id: int | None = None,
    limit: int = MAX_LESSONS,
    scan_limit: int = MAX_SCANNED,
) -> tuple[int, list[tuple[LessonCase, list[Target]]]]:
    """(lessons considered, the matching lessons with the drawings they are judged on).

    A lesson matches when its symbol, exchange, timeframes and the task tags
    of its drawings overlap the triggers (an empty trigger list matches
    anything) and it holds at least one drawing of a kind the skill is
    about on a timeframe the skill names. Phrases in the triggers are for
    chat routing, not for lessons.

    The symbol and exchange parts of the triggers filter in SQL, and the
    lessons are read newest first in pages until ``limit`` matching lessons
    are found (or ``scan_limit`` lessons were read), so a narrow skill
    still sees its older lessons behind many unrelated newer ones. The
    matches are replayed oldest first.
    """
    from sqlalchemy import func

    from app.services.learning.scope import scopes_overlap

    scope = trigger_scope(triggers)
    kinds = kinds_for(scope)
    conditions: list[Any] = [Lesson.status != "archived"]
    if user_id is not None:
        conditions.append(Lesson.user_id == user_id)
    if scope["symbols"]:
        conditions.append(func.upper(Lesson.symbol).in_(list(scope["symbols"])))
    if scope["exchanges"]:
        conditions.append(func.upper(Lesson.exchange).in_(list(scope["exchanges"])))
    wanted = max(1, int(limit))
    out: list[tuple[LessonCase, list[Target]]] = []
    seen = 0
    while len(out) < wanted and seen < scan_limit:
        page = list(
            db.scalars(
                select(Lesson)
                .where(*conditions)
                .order_by(Lesson.created_at.desc(), Lesson.id.desc())
                .offset(seen)
                .limit(min(SCAN_PAGE, scan_limit - seen))
            )
        )
        if not page:
            break
        seen += len(page)
        items_by_lesson: dict[str, list[LessonItem]] = {r.id: [] for r in page}
        for item in db.scalars(
            select(LessonItem)
            .where(LessonItem.lesson_id.in_(list(items_by_lesson)))
            .order_by(LessonItem.id)
        ):
            items_by_lesson[item.lesson_id].append(item)
        windows = load_windows(db, (row.agent_message_id for row in page))
        for row in page:
            case = lesson_case(
                row, items_by_lesson[row.id], windows.get(row.agent_message_id or "")
            )
            judged = [t for t in case.targets if t.kind in kinds]
            judged = _in_scope_targets(case, judged, scope)
            if not judged:
                continue
            if not scopes_overlap(scope, _lesson_scope(case, judged)):
                continue
            out.append((case, judged))
            if len(out) >= wanted:
                break
    out.sort(key=lambda entry: (entry[0].created, entry[0].lesson_id))
    return seen, out


def replay(
    db: Session,
    subject: ReplaySubject,
    *,
    tolerance: Tolerance | None = None,
    reader: BarReader | None = None,
    user_id: int | None = None,
    selected: tuple[int, list[tuple[LessonCase, list[Target]]]] | None = None,
) -> ReplayReport:
    """Replay ``subject`` over the matching lessons. Reads only; raises ReplayError.

    ``selected`` (from :func:`select_cases`) replays a given lesson set
    instead of the subject's own, so a baseline version is judged on
    exactly the lessons and drawings of the version it is compared with.
    """
    tol = tolerance or load_tolerance(db)
    prefs = replay_prefs(db, subject.tool_params)
    params = prefs.model_dump(mode="json")
    source = reader or CachedBars()
    if selected is None:
        selected = select_cases(db, subject.triggers, user_id=user_id)
    total, cases = selected
    # A skill that sets its own window is replayed on it; otherwise on the Analyst's.
    recorded = "analysis_bars" not in analysis_overrides(subject.tool_params)
    results = [
        _replay_one(db, case, targets, prefs, params, tol, source, recorded)
        for case, targets in cases
    ]
    passed = sum(1 for r in results if r.status == "passed")
    skipped = sum(1 for r in results if r.status == "skipped")
    evaluated = [r for r in results if r.status != "skipped"]
    pass_rate = round(passed / len(evaluated), RESULT_DIGITS) if evaluated else None
    mean = (
        round(sum(r.score or 0.0 for r in evaluated) / len(evaluated), RESULT_DIGITS)
        if evaluated
        else None
    )
    fingerprint = _hash(
        {
            "params": params,
            "tolerance": tol.to_dict(),
            "lessons": [[r.lesson_id, r.status, r.skip_code, r.input_hash] for r in results],
        }
    )
    return ReplayReport(
        lessons_total=total,
        lessons_matched=len(results),
        lessons_passed=passed,
        lessons_skipped=skipped,
        pass_rate=pass_rate,
        mean_score=mean,
        tolerance=tol,
        params=params,
        results=results,
        fingerprint=fingerprint,
    )


def compare_rates(current: float | None, previous: float | None) -> dict[str, Any]:
    """How a pass rate compares with the previous version's: better, worse, same or unknown."""
    if current is None or previous is None:
        return {"previous_pass_rate": previous, "change": None, "trend": "unknown"}
    change = round(current - previous, RESULT_DIGITS)
    trend = "same" if abs(change) < 1e-9 else ("better" if change > 0 else "worse")
    return {"previous_pass_rate": previous, "change": change, "trend": trend}


# Stored test runs.


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def baseline_of(row: Any) -> dict[str, Any] | None:
    """What a stored run was compared with: {version, role, pass_rate, ...} or None."""
    tol = row.tolerance if isinstance(row.tolerance, Mapping) else {}
    baseline = tol.get("baseline")
    return dict(baseline) if isinstance(baseline, Mapping) else None


def run_dict(row: Any, *, with_results: bool = True) -> dict[str, Any]:
    """A ``skill_test_runs`` row as JSON (the test route and the builder's tool)."""
    out: dict[str, Any] = {
        "id": row.id,
        "skill_version_id": row.skill_version_id,
        "status": row.status,
        "lessons_total": row.lessons_total,
        "lessons_matched": row.lessons_matched,
        "lessons_passed": row.lessons_passed,
        "lessons_skipped": row.lessons_skipped,
        "pass_rate": row.pass_rate,
        **compare_rates(row.pass_rate, row.previous_pass_rate),
        "baseline": baseline_of(row),
        "tolerance": row.tolerance,
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
    }
    if with_results:
        out["results"] = row.results
    return out


BASELINE_STATUSES: Final[frozenset[str]] = frozenset({"approved", "superseded"})


def baseline_version(db: Session, version: Any) -> Any:
    """The version a test run is compared with, or None.

    The skill's current approved version (the one approval would replace),
    else the nearest earlier version that was approved once (approved or
    superseded). Rejected versions and drafts never approved are never a
    baseline: comparing with them says nothing about the live skill.
    """
    from app.db.models.skill import Skill, SkillVersion

    skill = db.get(Skill, version.skill_id)
    current = skill.current_version if skill is not None else None
    if current is not None and current != version.version:
        row = db.scalar(
            select(SkillVersion).where(
                SkillVersion.skill_id == version.skill_id, SkillVersion.version == current
            )
        )
        if row is not None and row.status == "approved":
            return row
    return db.scalar(
        select(SkillVersion)
        .where(
            SkillVersion.skill_id == version.skill_id,
            SkillVersion.version < version.version,
            SkillVersion.status.in_(sorted(BASELINE_STATUSES)),
        )
        .order_by(SkillVersion.version.desc())
        .limit(1)
    )


def _baseline(
    db: Session,
    version: Any,
    tol: Tolerance,
    reader: BarReader | None,
    user_id: int | None,
    selected: tuple[int, list[tuple[LessonCase, list[Target]]]],
) -> dict[str, Any] | None:
    """The baseline version replayed now on the same lessons, tolerance and saved prefs.

    A stored figure from an older run could have covered other lessons, a
    different tolerance or different saved preferences; replay is
    deterministic and reads only the cache, so re-running is both cheap and
    the only comparable number.
    """
    row = baseline_version(db, version)
    if row is None:
        return None
    skill_current = row.status == "approved"
    out: dict[str, Any] = {
        "version": row.version,
        "skill_version_id": row.id,
        "role": "current" if skill_current else "earlier_approved",
        "tolerance": tol.to_dict(),
    }
    try:
        report = replay(
            db,
            ReplaySubject(row.triggers or {}, row.tool_params or {}, row.id),
            tolerance=tol,
            reader=reader,
            user_id=user_id,
            selected=selected,
        )
    except ReplayError as exc:
        return {**out, "pass_rate": None, "error": str(exc)}
    return {
        **out,
        "pass_rate": report.pass_rate,
        "lessons_passed": report.lessons_passed,
        "lessons_evaluated": report.evaluated,
        "fingerprint": report.fingerprint,
    }


def sweep_interrupted(db: Session) -> int:
    """Mark test runs still 'running' from a previous process as errors; returns how many.

    run_test commits a 'running' row before the replay starts, so a restart
    mid-replay would leave it running for ever: the page would keep its
    Test button disabled and the version could never get a finished run.
    Call this at startup, before any replay can be alive.
    """
    from app.db.base import utcnow
    from app.db.models.skill import SkillTestRun

    rows = db.scalars(select(SkillTestRun).where(SkillTestRun.status == "running")).all()
    for row in rows:
        row.status = "error"
        row.results = [{"error": "interrupted: the app stopped while this replay was running"}]
        row.finished_at = utcnow()
    if rows:
        db.commit()
    return len(rows)


def run_test(
    db: Session,
    skill_version_id: int,
    *,
    tolerance: Tolerance | None = None,
    reader: BarReader | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Replay a stored skill version and store the run; returns it as JSON. Commits.

    Raises ReplayError for an unknown version. A replay that fails on bad
    parameters is stored as an ``error`` run (so the version's page shows
    why) and the error is raised again for the caller.
    """
    import uuid

    from app.db.base import utcnow
    from app.db.models.skill import SkillTestRun, SkillVersion

    version = db.get(SkillVersion, skill_version_id)
    if version is None:
        raise ReplayError(f"skill version {skill_version_id} does not exist")
    row = SkillTestRun(
        id=str(uuid.uuid4()),
        skill_version_id=version.id,
        status="running",
        started_at=utcnow(),
    )
    db.add(row)
    # A draft moves to testing when its first replay starts (the service owns the states).
    from app.services.skills import service as skill_service

    skill_service.mark_testing(db, version)
    db.commit()
    subject = ReplaySubject(
        triggers=version.triggers or {},
        tool_params=version.tool_params or {},
        skill_version_id=version.id,
    )
    try:
        tol = tolerance or load_tolerance(db)
        selected = select_cases(db, subject.triggers, user_id=user_id)
        report = replay(
            db, subject, tolerance=tol, reader=reader, user_id=user_id, selected=selected
        )
        baseline = _baseline(db, version, tol, reader, user_id, selected)
    except ReplayError as exc:
        row.status = "error"
        row.results = [{"error": str(exc)}]
        row.finished_at = utcnow()
        db.commit()
        raise
    except Exception:
        logger.exception("Replay of skill version %s failed", skill_version_id)
        db.rollback()
        row = db.get(SkillTestRun, row.id) or row
        row.status = "error"
        row.results = [{"error": "the replay failed unexpectedly"}]
        row.finished_at = utcnow()
        db.commit()
        raise
    row.status = "finished"
    row.lessons_total = report.lessons_total
    row.lessons_matched = report.lessons_matched
    row.lessons_passed = report.lessons_passed
    row.lessons_skipped = report.lessons_skipped
    row.pass_rate = report.pass_rate
    row.previous_pass_rate = baseline.get("pass_rate") if baseline else None
    row.tolerance = {**report.tolerance_json(), "baseline": baseline}
    row.results = report.results_json()
    row.finished_at = utcnow()
    db.commit()
    return run_dict(row)
