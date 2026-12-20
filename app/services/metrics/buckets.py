"""Date bucketing in Indian Standard Time for the Learning dashboard.

Every stored time is UTC. The user trades on Indian exchanges, so a "day"
on the dashboard is an IST calendar day: an answer at 23:00 UTC belongs to
the next IST day (04:30). IST is UTC+05:30 all year (no daylight saving),
so a fixed offset is exact and needs no tz database.

A week starts on Monday (ISO weeks); its bucket key is the Monday's date.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Final, Literal

IST: Final = timezone(timedelta(hours=5, minutes=30), "IST")

Bucket = Literal["day", "week"]
BUCKETS: Final[tuple[Bucket, ...]] = ("day", "week")


def ist_date(moment: datetime) -> date:
    """The IST calendar date of an aware datetime (a naive one is taken as UTC)."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(IST).date()


def ist_today(now: datetime | None = None) -> date:
    return ist_date(now or datetime.now(UTC))


def bucket_start(day: date, bucket: Bucket) -> date:
    """The first IST date of the bucket ``day`` falls in."""
    if bucket == "week":
        return day - timedelta(days=day.weekday())
    return day


def bucket_key(moment: datetime, bucket: Bucket) -> str:
    """The ISO date string naming the bucket of ``moment``."""
    return bucket_start(ist_date(moment), bucket).isoformat()


def bucket_keys(first: date, last: date, bucket: Bucket) -> list[str]:
    """Every bucket key from the bucket of ``first`` to the bucket of ``last``, in order.

    Empty buckets are listed too, so a trend line shows a gap where nothing
    happened instead of joining two distant points.
    """
    if last < first:
        return []
    step = timedelta(days=7 if bucket == "week" else 1)
    current = bucket_start(first, bucket)
    end = bucket_start(last, bucket)
    out: list[str] = []
    while current <= end:
        out.append(current.isoformat())
        current += step
    return out


def utc_bounds(first: date, last: date) -> tuple[datetime, datetime]:
    """[start, end) in UTC covering the IST dates ``first`` to ``last`` inclusive."""
    start = datetime.combine(first, time.min, tzinfo=IST).astimezone(UTC)
    end = datetime.combine(last + timedelta(days=1), time.min, tzinfo=IST).astimezone(UTC)
    return start, end
