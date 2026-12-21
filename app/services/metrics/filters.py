"""Dashboard filters: parsed and validated once, then passed to every aggregation.

Filters come from query strings (the page's GET form and the JSON API), so
everything is checked here: unknown buckets, malformed dates, ranges that
are reversed or too long, and symbols or model ids with characters no real
value has. A bad value raises ``FilterError`` with a message the page shows.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Final

from app.services.metrics.buckets import BUCKETS, Bucket, bucket_start, ist_today

# The longest range per bucket: a year of days, two years of weeks. Longer
# ranges make unreadable charts and slower pages for no gain.
MAX_DAYS: Final[dict[str, int]] = {"hour": 7, "day": 366, "week": 731}
DEFAULT_DAYS: Final[dict[str, int]] = {"hour": 2, "day": 30, "week": 182}

_SYMBOL: Final = re.compile(r"^[A-Za-z0-9&._-]{1,64}$")
_TIMEFRAME: Final = re.compile(r"^[0-9]{0,4}[A-Za-z]{1,8}$")
_PROVIDER: Final = re.compile(r"^[a-z_]{1,16}$")
_SLUG: Final = re.compile(r"^[A-Za-z0-9._/:-]{1,128}$")
_PERSONA: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_KNOWLEDGE: Final = re.compile(r"^(best_practice|memory):([A-Za-z0-9-]{1,64})(?::([0-9]{1,12}))?$")
APPLIED_MODES: Final = ("with", "without")

FILTER_KEYS: Final = (
    "symbol",
    "timeframe",
    "persona",
    "model",
    "bucket",
    "from",
    "to",
    "knowledge",
    "applied",
)


class FilterError(ValueError):
    """A filter value the dashboard refuses (the message is safe to show)."""


@dataclass(frozen=True)
class ModelRef:
    """A model filter: the slug, and the provider when the value named one."""

    slug: str
    provider: str | None = None

    @property
    def value(self) -> str:
        return f"{self.provider}:{self.slug}" if self.provider else self.slug

    def matches(self, provider: str | None, slug: str | None) -> bool:
        if slug != self.slug:
            return False
        return self.provider is None or provider == self.provider


@dataclass(frozen=True)
class KnowledgeRef:
    """A best practice or memory, optionally at one version, applied to an analysis or not."""

    kind: str  # "best_practice" or "memory"
    id: str
    version: int | None = None

    @property
    def value(self) -> str:
        tail = f":{self.version}" if self.version is not None else ""
        return f"{self.kind}:{self.id}{tail}"

    @property
    def applied_key(self) -> str:
        """The list of an answer's ``applied`` record this kind is stored in."""
        return "best_practices" if self.kind == "best_practice" else "memories"

    def in_applied(self, applied: Mapping[str, Any]) -> bool:
        """True when the answer's ``applied`` record lists this item (at this version)."""
        items = applied.get(self.applied_key) if isinstance(applied, Mapping) else None
        if not isinstance(items, list):
            return False
        for item in items:
            if not isinstance(item, Mapping) or str(item.get("id")) != self.id:
                continue
            if self.version is None or item.get("version") == self.version:
                return True
        return False


@dataclass(frozen=True)
class MetricsFilter:
    """Validated filters. ``first`` and ``last`` are IST dates, both inclusive."""

    first: date
    last: date
    bucket: Bucket = "day"
    symbol: str | None = None
    timeframe: str | None = None
    persona: str | None = None
    model: ModelRef | None = None
    # Analyses with (or without) a best practice or memory applied: the
    # before and after view of an approval.
    knowledge: KnowledgeRef | None = None
    applied: str = "with"

    def to_dict(self) -> dict[str, Any]:
        return {
            "from": self.first.isoformat(),
            "to": self.last.isoformat(),
            "bucket": self.bucket,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "persona": self.persona,
            "model": self.model.value if self.model else None,
            "knowledge": self.knowledge.value if self.knowledge else None,
            "applied": self.applied if self.knowledge else None,
        }

    def knowledge_ok(self, applied: Mapping[str, Any]) -> bool:
        """True when an analysis with this ``applied`` record passes the knowledge filter."""
        if self.knowledge is None:
            return True
        listed = self.knowledge.in_applied(applied)
        return listed if self.applied == "with" else not listed

    def query(self) -> dict[str, str]:
        """The non-empty filters as query string pairs (for links and the API URL)."""
        return {k: str(v) for k, v in self.to_dict().items() if v not in (None, "")}


def _text(raw: Mapping[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _date(text: str | None, label: str) -> date | None:
    if text is None:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()  # noqa: DTZ007 (a calendar date)
    except ValueError:
        raise FilterError(f"The {label} date must look like 2026-01-31.") from None


def parse_model(text: str | None) -> ModelRef | None:
    """``provider:slug`` or a bare slug. The provider part is optional."""
    if text is None:
        return None
    provider, sep, slug = text.partition(":")
    if not sep:
        provider, slug = "", text
    if provider and not _PROVIDER.fullmatch(provider):
        raise FilterError("The model filter names an unknown provider.")
    if not _SLUG.fullmatch(slug):
        raise FilterError("The model filter is not a model id.")
    return ModelRef(slug=slug, provider=provider or None)


def parse_knowledge(text: str | None) -> KnowledgeRef | None:
    """``best_practice:<id>[:<version>]`` or ``memory:<id>[:<version>]``."""
    if text is None:
        return None
    match = _KNOWLEDGE.fullmatch(text)
    if match is None:
        raise FilterError("The knowledge filter must name a best practice or a memory.")
    version = int(match.group(3)) if match.group(3) else None
    return KnowledgeRef(kind=match.group(1), id=match.group(2), version=version)


def parse_filters(raw: Mapping[str, Any], *, today: date | None = None) -> MetricsFilter:
    """Validate query parameters into a ``MetricsFilter``. Raises ``FilterError``."""
    bucket_text = _text(raw, "bucket") or "day"
    if bucket_text not in BUCKETS:
        raise FilterError("The grouping must be hour, day or week.")
    bucket: Bucket = "week" if bucket_text == "week" else "hour" if bucket_text == "hour" else "day"

    symbol = _text(raw, "symbol")
    if symbol is not None:
        if not _SYMBOL.fullmatch(symbol):
            raise FilterError("The symbol filter has characters a symbol never has.")
        symbol = symbol.upper()
    timeframe = _text(raw, "timeframe")
    if timeframe is not None and not _TIMEFRAME.fullmatch(timeframe):
        raise FilterError("The timeframe filter is not a timeframe code.")
    persona = _text(raw, "persona")
    if persona is not None and not _PERSONA.fullmatch(persona):
        raise FilterError("The persona filter is not a persona id.")
    model = parse_model(_text(raw, "model"))
    knowledge = parse_knowledge(_text(raw, "knowledge"))
    applied = _text(raw, "applied") or "with"
    if applied not in APPLIED_MODES:
        raise FilterError("The applied filter must be with or without.")

    end_day = today or ist_today()
    last = _date(_text(raw, "to"), "end") or end_day
    first = _date(_text(raw, "from"), "start") or last - timedelta(days=DEFAULT_DAYS[bucket] - 1)
    if first > last:
        raise FilterError("The start date is after the end date.")
    if (last - first).days + 1 > MAX_DAYS[bucket]:
        limit = MAX_DAYS[bucket]
        raise FilterError(f"Pick at most {limit} days when grouping by {bucket}.")
    if bucket == "week":
        # The first bucket is keyed by its Monday; loading rows only from a
        # mid-week start would leave that week with part of its days and a
        # falsely low first point. Snapping (after the size check, so a range
        # at the limit stays valid) makes every week but the current one whole.
        first = bucket_start(first, "week")
    return MetricsFilter(
        first=first,
        last=last,
        bucket=bucket,
        symbol=symbol,
        timeframe=timeframe,
        persona=persona,
        model=model,
        knowledge=knowledge,
        applied=applied,
    )


def default_filters(*, today: date | None = None) -> MetricsFilter:
    return parse_filters({}, today=today)
