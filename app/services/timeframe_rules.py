"""Parse and validate custom timeframe codes, and choose their base interval.

Pure functions, no database. The service layer passes in the broker codes
that are currently available, so the same rules serve the Timeframes page,
the JSON API and, later, the agents.

Codes
- Intraday: ``<n>m`` (minutes), ``<n>h`` or ``<n>H`` (hours), ``<n>s``
  (seconds). Lower-case ``m`` is minutes; upper-case ``M`` is months.
- A day or longer: ``D`` / ``<n>D``, ``W`` / ``<n>W``, ``M`` / ``<n>M``,
  ``Q`` / ``<n>Q``, ``Y`` / ``<n>Y``. Words such as "Quarterly" or "2 weeks"
  are accepted too.

Every code has one canonical spelling so two spellings of the same bar size
cannot become two timeframes: 120m and 2H are both ``2h``, 1D is ``D``, 3M
is ``Q``, 12M is ``Y`` and 2Q is ``6M``. Hours keep the SDK spelling ``2h``
with the display label ``2H``, as broker hours do.

Families and rules
- intraday: bars of a fixed length, anchored at each session open and never
  crossing a session boundary (app/services/sessions.py).
- days: consecutive trading days grouped by a count of weekdays since the
  epoch Monday 1970-01-05 (calendar days for markets that trade every day).
  A fixed epoch, rather than the first bar of a request, keeps every bar
  stable however much history is loaded and as new days arrive; a holiday
  leaves its group one day short instead of shifting all later groups.
- weeks: ISO weeks (Monday start) grouped from the same epoch Monday, so a
  2W bar always covers the same week pair.
- months: calendar months grouped from January, so Q is Jan/Apr/Jul/Oct and
  Y is the calendar year.
Every bar of a day or longer is stamped at its first trading day.

Base choice: the largest available broker interval that divides the target
evenly. Intraday targets that no intraday base divides are rejected; targets
of a day or more always use D (W and M are themselves built from D).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Any, Final, Literal

from app.core.markets import interval_unit

Family = Literal["intraday", "days", "weeks", "months"]

RULE_VERSION: Final = 1
EPOCH_MONDAY: Final = date(1970, 1, 5)
SESSION_OPEN_ANCHOR: Final = "session_open"
EPOCH_ANCHOR: Final = f"epoch:{EPOCH_MONDAY.isoformat()}"
CALENDAR_ANCHOR: Final = "calendar"

DAY_SECONDS: Final = 86_400
# Upper bounds keep codes short (the column is 16 characters) and stop
# meaningless requests such as a 5000-week bar. Intraday bars must be
# shorter than a day; a day or more is built from D.
MAX_DAYS: Final = 60
MAX_WEEKS: Final = 52
MAX_MONTHS: Final = 60
MAX_CODE_LENGTH: Final = 16

_UNIT_SECONDS: Final[dict[str, int]] = {"second": 1, "minute": 60, "hour": 3600}
_APPROX_SECONDS: Final[dict[str, float]] = {
    "second": 1,
    "minute": 60,
    "hour": 3600,
    "day": DAY_SECONDS,
    "week": 7 * DAY_SECONDS,
    "month": 30.44 * DAY_SECONDS,
    "quarter": 91.31 * DAY_SECONDS,
    "year": 365.25 * DAY_SECONDS,
}

# Unit tokens. Single letters are case-sensitive where it matters (m is
# minutes, M is months); longer words are matched case-insensitively.
_LETTER_UNITS: Final[dict[str, str]] = {
    "s": "second",
    "S": "second",
    "m": "minute",
    "h": "hour",
    "H": "hour",
    "d": "day",
    "D": "day",
    "w": "week",
    "W": "week",
    "M": "month",
    "q": "quarter",
    "Q": "quarter",
    "y": "year",
    "Y": "year",
}
_WORD_UNITS: Final[dict[str, str]] = {
    "sec": "second",
    "secs": "second",
    "second": "second",
    "seconds": "second",
    "min": "minute",
    "mins": "minute",
    "minute": "minute",
    "minutes": "minute",
    "hr": "hour",
    "hrs": "hour",
    "hour": "hour",
    "hours": "hour",
    "hourly": "hour",
    "day": "day",
    "days": "day",
    "daily": "day",
    "wk": "week",
    "wks": "week",
    "week": "week",
    "weeks": "week",
    "weekly": "week",
    "mo": "month",
    "mon": "month",
    "month": "month",
    "months": "month",
    "monthly": "month",
    "qtr": "quarter",
    "quarter": "quarter",
    "quarters": "quarter",
    "quarterly": "quarter",
    "yr": "year",
    "yrs": "year",
    "year": "year",
    "years": "year",
    "yearly": "year",
    "annual": "year",
    "annually": "year",
}
# Units that may be written without a number ("D", "Quarterly", "H").
_IMPLIED_ONE: Final[frozenset[str]] = frozenset({"hour", "day", "week", "month", "quarter", "year"})
_CODE: Final = re.compile(r"^(\d{1,5})?\s*([A-Za-z]{1,10})$")


class TimeframeRuleError(ValueError):
    """A timeframe code that cannot be parsed or built. The message is user-facing."""


@dataclass(frozen=True, slots=True)
class TimeframeSpec:
    """A parsed, canonical timeframe.

    ``count`` is the bar length in seconds for the intraday family, and the
    number of days, weeks or months otherwise.
    """

    code: str
    display: str
    unit: str  # a member of app.core.markets.TIMEFRAME_UNITS
    multiplier: int
    family: Family
    count: int

    @property
    def is_intraday(self) -> bool:
        return self.family == "intraday"

    @property
    def seconds(self) -> int:
        """Bar length in seconds (intraday only)."""
        if not self.is_intraday:
            raise TimeframeRuleError(f"{self.display} is not an intraday timeframe")
        return self.count

    @property
    def approx_seconds(self) -> float:
        """Rough bar length, for ordering timeframes from short to long."""
        return _APPROX_SECONDS[self.unit] * self.multiplier


@dataclass(frozen=True, slots=True)
class CustomPlan:
    """How a custom timeframe is built: what the timeframes row stores."""

    spec: TimeframeSpec
    base_code: str
    rule: dict[str, Any]
    session_anchor: str
    description: str

    @property
    def base_bars_per_bar(self) -> int | None:
        if not self.spec.is_intraday:
            return None
        return self.spec.seconds // intraday_seconds(self.base_code)


def parse_timeframe(text: str) -> TimeframeSpec:
    """Parse a typed timeframe into its canonical spec. Raises TimeframeRuleError."""
    raw = (text or "").strip()
    if not raw:
        raise TimeframeRuleError("enter a timeframe code such as 75m, 2H, 2D, 2W or Q")
    match = _CODE.match(raw)
    if not match:
        raise TimeframeRuleError(
            f"{raw!r} is not a timeframe code; use a number and a unit such as 75m, 2H, 3D or 2W"
        )
    number_text, token = match.groups()
    unit = _LETTER_UNITS.get(token) if len(token) == 1 else _WORD_UNITS.get(token.lower())
    if unit is None:
        raise TimeframeRuleError(
            f"unknown unit {token!r}; use s, m (minutes), h, D, W, M (months), Q or Y"
        )
    if number_text is None:
        if unit not in _IMPLIED_ONE:
            raise TimeframeRuleError(f"{raw!r} needs a number, for example 75{token}")
        number = 1
    else:
        number = int(number_text)
    if number <= 0:
        raise TimeframeRuleError("the number in a timeframe must be at least 1")
    return _canonical(unit, number)


def _canonical(unit: str, number: int) -> TimeframeSpec:
    if unit in _UNIT_SECONDS:
        return _intraday_spec(number * _UNIT_SECONDS[unit])
    if unit == "day":
        if number > MAX_DAYS:
            raise TimeframeRuleError(f"day timeframes go up to {MAX_DAYS}D")
        code = "D" if number == 1 else f"{number}D"
        return TimeframeSpec(code, code, "day", number, "days", number)
    if unit == "week":
        if number > MAX_WEEKS:
            raise TimeframeRuleError(f"week timeframes go up to {MAX_WEEKS}W")
        code = "W" if number == 1 else f"{number}W"
        return TimeframeSpec(code, code, "week", number, "weeks", number)
    months = number * {"month": 1, "quarter": 3, "year": 12}[unit]
    return _month_spec(months)


def _intraday_spec(seconds: int) -> TimeframeSpec:
    if seconds >= DAY_SECONDS:
        raise TimeframeRuleError("intraday timeframes must be shorter than a day; use D or nD")
    if seconds % 3600 == 0:
        hours = seconds // 3600
        return TimeframeSpec(f"{hours}h", f"{hours}H", "hour", hours, "intraday", seconds)
    if seconds % 60 == 0:
        minutes = seconds // 60
        return TimeframeSpec(f"{minutes}m", f"{minutes}m", "minute", minutes, "intraday", seconds)
    return TimeframeSpec(f"{seconds}s", f"{seconds}s", "second", seconds, "intraday", seconds)


def _month_spec(months: int) -> TimeframeSpec:
    if months > MAX_MONTHS:
        raise TimeframeRuleError(f"month timeframes go up to {MAX_MONTHS}M ({MAX_MONTHS // 12}Y)")
    if months % 12 == 0:
        years = months // 12
        code = "Y" if years == 1 else f"{years}Y"
        return TimeframeSpec(code, code, "year", years, "months", months)
    if months == 3:
        return TimeframeSpec("Q", "Q", "quarter", 1, "months", 3)
    code = "M" if months == 1 else f"{months}M"
    return TimeframeSpec(code, code, "month", months, "months", months)


def intraday_seconds(code: str) -> int:
    """Length in seconds of an intraday broker code ("15m" -> 900). Raises ValueError."""
    unit, multiplier = interval_unit(code)
    if unit not in _UNIT_SECONDS:
        raise ValueError(f"{code} is not an intraday interval")
    return _UNIT_SECONDS[unit] * multiplier


def _intraday_bases(codes: Iterable[str]) -> dict[str, int]:
    bases: dict[str, int] = {}
    for code in codes:
        try:
            bases[code] = intraday_seconds(code)
        except ValueError:
            continue
    return bases


def choose_base(spec: TimeframeSpec, available: Iterable[str]) -> str:
    """The largest available broker interval that divides ``spec`` evenly.

    ``available`` are broker codes (source "broker", available). Raises
    TimeframeRuleError with a message that names what is available.
    """
    codes = list(available)
    if not spec.is_intraday:
        if "D" not in codes:
            raise TimeframeRuleError(
                f"{spec.display} is built from D bars, and the broker does not offer D"
            )
        return "D"
    bases = _intraday_bases(codes)
    if not bases:
        raise TimeframeRuleError("the broker offers no intraday intervals to build from")
    dividing = [(seconds, code) for code, seconds in bases.items() if spec.seconds % seconds == 0]
    if not dividing:
        listed = " ".join(code for code, _ in sorted(bases.items(), key=lambda item: item[1]))
        raise TimeframeRuleError(
            f"no broker interval divides {spec.display} evenly (intraday bases: {listed})"
        )
    return max(dividing)[1]


def build_plan(text: str, available: Iterable[str]) -> CustomPlan:
    """Parse ``text`` and work out its base, rule and anchor."""
    spec = parse_timeframe(text)
    base = choose_base(spec, available)
    return plan_for(spec, base)


def plan_for(spec: TimeframeSpec, base: str) -> CustomPlan:
    rule: dict[str, Any] = {"version": RULE_VERSION, "family": spec.family, "base": base}
    if spec.is_intraday:
        base_seconds = intraday_seconds(base)
        if spec.seconds % base_seconds:
            raise TimeframeRuleError(f"{base} does not divide {spec.display} evenly")
        rule |= {
            "seconds": spec.seconds,
            "base_seconds": base_seconds,
            "anchor": SESSION_OPEN_ANCHOR,
        }
        per_bar = spec.seconds // base_seconds
        description = (
            f"{spec.display} bars built from {base} ({per_bar} base bar"
            f"{'s' if per_bar > 1 else ''} each), anchored at each session open; "
            "a bar never crosses a session boundary and a bar cut short by the "
            "session end is flagged as truncated."
        )
        anchor = SESSION_OPEN_ANCHOR
    elif spec.family == "months":
        rule |= {"count": spec.count, "anchor": CALENDAR_ANCHOR}
        anchor = CALENDAR_ANCHOR
        description = (
            f"{spec.display} bars built from D over calendar periods of {spec.count} "
            f"month{'s' if spec.count > 1 else ''}, stamped at each period's first trading day."
        )
    else:
        rule |= {"count": spec.count, "anchor": EPOCH_ANCHOR}
        anchor = EPOCH_ANCHOR
        what = "trading days" if spec.family == "days" else "ISO weeks"
        description = (
            f"{spec.display} bars built from D, grouping {spec.count} {what} counted from "
            f"the fixed epoch Monday {EPOCH_MONDAY.isoformat()} so bars never shift as data "
            "arrives, stamped at each group's first trading day."
        )
    return CustomPlan(
        spec=spec, base_code=base, rule=rule, session_anchor=anchor, description=description
    )


def plan_from_row(code: str, base_code: str | None, rule_json: Any) -> CustomPlan:
    """Rebuild the plan of a stored custom timeframe, checking it is consistent.

    The stored rule is the source of truth for the base; the code fixes the
    bar size. A row whose rule does not match its code (edited by hand, or
    from a future version) is refused rather than guessed at.
    """
    spec = parse_timeframe(code)
    if spec.code != code:
        raise TimeframeRuleError(f"stored custom timeframe {code!r} is not in canonical form")
    if not isinstance(rule_json, dict) or rule_json.get("version") != RULE_VERSION:
        raise TimeframeRuleError(f"custom timeframe {code} has an unsupported rule; recreate it")
    base = rule_json.get("base") or base_code
    if not isinstance(base, str) or base != base_code or rule_json.get("family") != spec.family:
        raise TimeframeRuleError(f"custom timeframe {code} has an inconsistent rule; recreate it")
    return plan_for(spec, base)
