"""Build longer bars from shorter ones. Pure functions, no database.

Two builders share one aggregation rule: open first, high max, low min,
close last, volume sum, oi last.

From D bars (``resample_daily``): W, M and custom day multiples
- A ``CalendarRule`` maps each IST trading date to a period. W is the
  Monday to Friday week and M the calendar month (docs/phase0-research.md,
  section d, step 10); custom rules add nD, nW, nM, Q and Y with the anchors
  described in app/services/timeframe_rules.py (a fixed epoch Monday for day
  and week multiples, calendar months for M, Q and Y).
- Each period is stamped at its first trading day (the ts of its first D
  bar), so these bars line up with D bars on a chart.
- The last period is flagged incomplete while it is still running.

From intraday bars (``resample_intraday``): custom intraday timeframes
- Bars are cut per session (app/services/sessions.py): each session restarts
  at its anchor and no bar crosses a session boundary.
- A bar whose nominal end lies past the session close is flagged
  ``session_truncated`` (a 2H bar starting 15:15 on NSE covers 15 minutes).
  That is a property of the session, not of missing data.
- Base bars before the session anchor (a pre-open bar) are folded into the
  first bar of the session.
- Only the last bar of the latest session can be ``incomplete``: while its
  session is still running, or while the base data it was built from was
  fetched before the bar's end (plus BAR_SETTLE_GRACE). The cache refreshes a
  tail on a 5 minute TTL, so a bar built at 15:31 from a 15:15 base bar
  fetched at 15:28 is still missing its last minutes and must not be served
  as final. Base bars that simply stop early (an illiquid symbol on a
  finished session) do not make a bar incomplete.
- The last period of a day-or-longer rule is incomplete while its calendar
  period runs or while its last D bar is today's (a weekend special session
  is mapped into the preceding week but trades after that Friday).

Days come from the bars themselves, never from a holiday calendar, so a
week with a holiday simply has four D bars and a holiday leaves no session.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final, Literal

from app.db.repositories.ohlcv import BarRow
from app.services.sessions import SessionHint, SessionWindow, ist_date, split_sessions
from app.services.timeframe_rules import EPOCH_MONDAY, TimeframeSpec

ResampleRule = Literal["W", "M"]
RULES: Final[tuple[str, ...]] = ("W", "M")

FRIDAY: Final = 4
SATURDAY: Final = 5
SUNDAY: Final = 6
# A base bar fetched less than this long after its end may still be revised
# by the broker (its last trades arrive late), so a custom bar built from it
# stays incomplete until the cache refetches it.
BAR_SETTLE_GRACE: Final = 120

__all__ = [
    "BAR_SETTLE_GRACE",
    "FRIDAY",
    "RULES",
    "SUNDAY",
    "CalendarRule",
    "CustomBarRow",
    "ResampleRule",
    "ResampledRow",
    "calendar_rule",
    "period_end",
    "period_start",
    "resample_daily",
    "resample_intraday",
]


class ResampledRow(BarRow):
    complete: bool


class CustomBarRow(BarRow):
    incomplete: bool
    session_truncated: bool


@dataclass(frozen=True, slots=True)
class CalendarRule:
    """Maps IST trading dates to periods of ``count`` days, weeks or months.

    Day periods count weekdays since EPOCH_MONDAY when ``weekdays_only``
    (exchanges with a Monday to Friday week), so a Saturday or Sunday
    special session joins the period of the following Monday; for markets
    open every day they count calendar days. Week periods group ISO weeks
    from the same epoch Monday. Month periods group calendar months from
    January of year 0, so Q starts in January, April, July and October.
    """

    unit: Literal["day", "week", "month"]
    count: int = 1
    weekdays_only: bool = True

    def __post_init__(self) -> None:
        if self.count < 1:
            raise ValueError("count must be at least 1")
        if self.unit not in ("day", "week", "month"):
            raise ValueError(f"unsupported calendar unit: {self.unit!r}")

    def index(self, day: date) -> int:
        """Period number holding ``day``; consecutive periods differ by one."""
        if self.unit == "day":
            return _day_number(day, self.weekdays_only) // self.count
        if self.unit == "week":
            return ((day - EPOCH_MONDAY).days // 7) // self.count
        return (day.year * 12 + day.month - 1) // self.count

    def first_day(self, index: int) -> date:
        """First calendar date that maps to period ``index``."""
        if self.unit == "day":
            number = index * self.count
            if not self.weekdays_only:
                return EPOCH_MONDAY + timedelta(days=number)
            day = _weekday_from_number(number)
            # The weekend before a Monday maps to that Monday's number.
            return day - timedelta(days=2) if day.weekday() == 0 else day
        if self.unit == "week":
            return EPOCH_MONDAY + timedelta(days=7 * self.count * index)
        month = index * self.count
        return date(month // 12, month % 12 + 1, 1)

    def last_day(self, index: int, *, week_last_weekday: int = SUNDAY) -> date:
        """Last calendar date of period ``index``.

        For week periods ``week_last_weekday`` picks the last day: SUNDAY
        covers every date that maps to the period, FRIDAY says when a
        Monday to Friday trading week is over.
        """
        if self.unit == "day":
            number = index * self.count + self.count - 1
            if not self.weekdays_only:
                return EPOCH_MONDAY + timedelta(days=number)
            return _weekday_from_number(number)
        if self.unit == "week":
            last_monday = self.first_day(index) + timedelta(days=7 * (self.count - 1))
            return last_monday + timedelta(days=week_last_weekday)
        month = index * self.count + self.count  # first month of the next period
        return date(month // 12, month % 12 + 1, 1) - timedelta(days=1)


def _day_number(day: date, weekdays_only: bool) -> int:
    """Days since EPOCH_MONDAY, counting only weekdays strictly before ``day``."""
    offset = (day - EPOCH_MONDAY).days
    if not weekdays_only:
        return offset
    weeks, rest = divmod(offset, 7)
    return weeks * 5 + min(rest, 5)


def _weekday_from_number(number: int) -> date:
    weeks, rest = divmod(number, 5)
    return EPOCH_MONDAY + timedelta(days=7 * weeks + rest)


def calendar_rule(spec: TimeframeSpec, *, exchange: str) -> CalendarRule:
    """The CalendarRule for a day-or-longer spec on ``exchange``."""
    if spec.is_intraday:
        raise ValueError(f"{spec.display} is intraday; use resample_intraday")
    unit: Literal["day", "week", "month"]
    if spec.family == "days":
        unit = "day"
    elif spec.family == "weeks":
        unit = "week"
    else:
        unit = "month"
    return CalendarRule(unit, spec.count, weekdays_only=exchange != "CRYPTO")


def _as_rule(rule: ResampleRule | CalendarRule) -> CalendarRule:
    if isinstance(rule, CalendarRule):
        return rule
    if rule == "W":
        return CalendarRule("week")
    if rule == "M":
        return CalendarRule("month")
    raise ValueError(f"unsupported resample rule: {rule!r}")


def period_start(day: date, rule: ResampleRule | CalendarRule) -> date:
    calendar = _as_rule(rule)
    return calendar.first_day(calendar.index(day))


def period_end(
    day: date, rule: ResampleRule | CalendarRule, *, week_last_weekday: int = SUNDAY
) -> date:
    """Last calendar day of the period holding ``day``.

    For W the default is Sunday so the period covers every date that maps to
    the week; pass FRIDAY to ask when an exchange's trading week is over.
    """
    calendar = _as_rule(rule)
    return calendar.last_day(calendar.index(day), week_last_weekday=week_last_weekday)


def _sorted_unique(rows: Iterable[BarRow]) -> list[BarRow]:
    """Rows by ts; for a repeated ts the last one wins (as the cache upsert does)."""
    by_ts: dict[int, BarRow] = {}
    for row in rows:
        by_ts[int(row["ts"])] = row
    return [by_ts[ts] for ts in sorted(by_ts)]


def _aggregate(stamp: int, group: Sequence[BarRow]) -> BarRow:
    return BarRow(
        ts=stamp,
        open=float(group[0]["open"]),
        high=float(max(row["high"] for row in group)),
        low=float(min(row["low"] for row in group)),
        close=float(group[-1]["close"]),
        volume=float(sum(row.get("volume", 0.0) or 0.0 for row in group)),
        oi=float(group[-1].get("oi", 0.0) or 0.0),
    )


def resample_daily(
    rows: Sequence[BarRow],
    rule: ResampleRule | CalendarRule,
    *,
    today: date,
    week_last_weekday: int = FRIDAY,
) -> list[ResampledRow]:
    """Aggregate D ``rows`` into periods of ``rule``, oldest first.

    ``today`` is the current IST date; the last period is incomplete when
    its trading period has not ended before today, or when its last D bar is
    today's (a Saturday or Sunday special session belongs to the week before
    it but is still trading). ``week_last_weekday`` is FRIDAY for exchanges
    with a Monday to Friday week and SUNDAY for CRYPTO.
    """
    calendar = _as_rule(rule)
    ordered = _sorted_unique(rows)
    groups: list[tuple[int, list[BarRow]]] = []
    for row in ordered:
        index = calendar.index(ist_date(int(row["ts"])))
        if groups and groups[-1][0] == index:
            groups[-1][1].append(row)
        else:
            groups.append((index, [row]))

    out: list[ResampledRow] = []
    for _index, group in groups:
        bar = _aggregate(int(group[0]["ts"]), group)
        out.append(ResampledRow(**bar, complete=True))
    if out:
        last_index, last_group = groups[-1]
        ends = calendar.last_day(last_index, week_last_weekday=week_last_weekday)
        last_day = ist_date(int(last_group[-1]["ts"]))
        out[-1]["complete"] = ends < today and last_day < today
    return out


def resample_intraday(
    rows: Sequence[BarRow],
    *,
    seconds: int,
    base_seconds: int,
    exchange: str,
    now_ts: int,
    tail: bool = True,
    hint: SessionHint | None = None,
    known: Mapping[date, SessionWindow] | None = None,
    data_as_of: int | None = None,
) -> list[CustomBarRow]:
    """Aggregate intraday base ``rows`` into session-anchored bars of ``seconds``.

    ``base_seconds`` is the base bar length and must divide ``seconds``.
    ``now_ts`` is the clock. ``tail`` says the rows reach the live edge of the
    series; when false (a window in the past) the last bar is never flagged
    incomplete. ``hint`` overrides the exchange hours and ``known`` gives
    exchange-level session windows per date (see sessions.split_sessions).
    ``data_as_of`` is when the newest base bars were fetched (epoch seconds;
    defaults to ``now_ts``): the last bar stays incomplete until base data
    fetched after its end plus BAR_SETTLE_GRACE is in.
    """
    if base_seconds <= 0 or seconds <= 0 or seconds % base_seconds:
        raise ValueError("base_seconds must be positive and divide seconds evenly")
    ordered = _sorted_unique(rows)
    if not ordered:
        return []
    stamps = [int(row["ts"]) for row in ordered]
    sessions = split_sessions(
        stamps,
        base_seconds=base_seconds,
        exchange=exchange,
        now_ts=now_ts,
        hint=hint,
        known=known,
    )
    as_of = now_ts if data_as_of is None else data_as_of

    out: list[CustomBarRow] = []
    for number, session in enumerate(sessions):
        latest = number == len(sessions) - 1
        bins: list[tuple[int, list[BarRow]]] = []
        for row in ordered[session.start : session.stop]:
            # Pre-open bars (before the anchor) join the first bar.
            offset = max(0, int(row["ts"]) - session.anchor_ts)
            start = session.anchor_ts + (offset // seconds) * seconds
            if bins and bins[-1][0] == start:
                bins[-1][1].append(row)
            else:
                bins.append((start, [row]))
        for position, (start, group) in enumerate(bins):
            nominal_end = start + seconds
            incomplete = False
            if latest and position == len(bins) - 1:
                bar_end = min(nominal_end, session.close_ts)
                unsettled = tail and as_of < bar_end + BAR_SETTLE_GRACE
                incomplete = session.in_progress or unsettled
            out.append(
                CustomBarRow(
                    **_aggregate(start, group),
                    incomplete=incomplete,
                    session_truncated=nominal_end > session.close_ts,
                )
            )
    return out
