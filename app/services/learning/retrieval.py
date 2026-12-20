"""Which approved knowledge the Analyst applies on a turn: deterministic, no vector DB.

``select_applicable`` picks approved memories and enabled best practices
whose scope matches the turn (symbol, exchange, the chart timeframe and the
top-down stack, task tags), ranks them, and fits them into a token budget:

1. scope filter: a non-empty scope list must intersect the turn's values
   (scope.match_score). Task tags filter only when the turn has specific
   tags; a general analysis request ("analyse this chart") keeps tagged
   items, since a full analysis covers every task;
2. rank: specificity score (symbol > timeframe > tag > exchange), then a
   bonus for a best practice backed by an important lesson, then recency
   of the last change, then id, so the same inputs always give the same
   order;
3. budget: items are added in rank order while their estimated tokens fit;
   an item that does not fit is skipped and smaller ones may still follow.
   The estimate is characters / 4, rounded up, which is close enough for
   English and keeps the context bounded.

The current analysis_prefs always come along (they are not budgeted: the
tools use them on every call anyway). Each item carries its id and version
so the answer's ``applied`` record pins exactly what the model saw.

Task tags are inferred from the user's message by keyword (infer_task_tags),
with the same vocabulary the Reflection agent uses for scopes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import BestPractice, BestPracticeVersion, MemoryLink
from app.services.analysis.prefs import AnalysisPrefs, get_analysis_prefs
from app.services.learning import scope as scope_mod
from app.services.learning.memory_store import MemoryStore

logger = logging.getLogger(__name__)

DEFAULT_BUDGET: Final = 1200
IMPORTANT_BONUS: Final = 1
GENERAL_TAG: Final = "analysis"

# Keyword vocabulary for task tags (whole words, case-insensitive).
TASK_KEYWORDS: Final[dict[str, tuple[str, ...]]] = {
    "balance_zone": ("balance", "range", "consolidation", "box", "sideways", "base"),
    "trend": ("trend", "trendline", "trend line", "uptrend", "downtrend", "higher high"),
    "swing": ("swing", "swings", "pivot", "pivots", "hh", "hl", "lh", "ll"),
    "support_resistance": ("support", "resistance", "level", "levels", "demand", "supply"),
    "indicator": ("indicator", "ema", "sma", "rsi", "macd", "atr", "adx", "vwap", "bollinger"),
    "topdown": ("top-down", "top down", "topdown", "multi timeframe", "higher timeframe"),
    "zone": ("zone", "zones"),
}
GENERAL_WORDS: Final[tuple[str, ...]] = (
    "analyse",
    "analyze",
    "analysis",
    "review",
    "overview",
    "structure",
    "outlook",
)


def _pattern(words: Iterable[str]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(w).replace(r"\ ", r"[\s-]+") for w in words)
    return re.compile(rf"(?<![\w-])(?:{alternatives})(?![\w-])", re.IGNORECASE)


_TAG_PATTERNS: Final = {tag: _pattern(words) for tag, words in TASK_KEYWORDS.items()}
_GENERAL: Final = _pattern(GENERAL_WORDS)


def infer_task_tags(text: str | None) -> list[str]:
    """Task tags a message is about, sorted; ``analysis`` marks a general request."""
    if not text:
        return []
    tags = {tag for tag, pattern in _TAG_PATTERNS.items() if pattern.search(text)}
    if _GENERAL.search(text):
        tags.add(GENERAL_TAG)
    return sorted(tags)


def estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


@dataclass(slots=True)
class Applicable:
    """What a turn applies: items with ids and versions, plus the prefs."""

    memories: list[dict[str, Any]] = field(default_factory=list)
    best_practices: list[dict[str, Any]] = field(default_factory=list)
    prefs: dict[str, Any] = field(default_factory=dict)
    task_tags: list[str] = field(default_factory=list)
    budget: int = DEFAULT_BUDGET
    tokens_used: int = 0
    skipped: list[dict[str, Any]] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.memories and not self.best_practices

    def items(self) -> list[dict[str, Any]]:
        """Best practices, then memories, each in rank order."""
        return [*self.best_practices, *self.memories]

    def applied_record(self) -> dict[str, Any]:
        """The message's ``applied`` field: ids and versions only.

        The keys of earlier phases (memories, best_practices, skills) stay
        so a reader of old and new messages sees one shape; ``preferences``
        is added only when the saved prefs differ from the defaults.
        """
        out: dict[str, Any] = {
            "memories": [
                {"id": m["id"], "version": m["version"], "title": m["title"]} for m in self.memories
            ],
            "best_practices": [
                {"id": b["id"], "version": b["version"], "title": b["title"]}
                for b in self.best_practices
            ],
            "skills": [],
        }
        changed = self.prefs.get("changed") or {}
        if changed:
            out["preferences"] = {
                "fingerprint": self.prefs.get("fingerprint"),
                "changed": sorted(changed),
            }
        return out


def _prefs_summary(prefs: AnalysisPrefs) -> dict[str, Any]:
    values = prefs.model_dump(mode="json")
    defaults = AnalysisPrefs().model_dump(mode="json")
    changed = {k: v for k, v in values.items() if defaults.get(k) != v}
    digest = hashlib.sha256(
        json.dumps(values, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    return {"values": values, "changed": changed, "fingerprint": digest}


def _memory_title(text: str, limit: int = 60) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0] or text[:limit]
    return cut.rstrip(" ,;:.") + "..."


def _memory_candidates(db: Session, store: MemoryStore | None) -> list[dict[str, Any]]:
    if store is None:
        return []
    try:
        records = store.list()
    except Exception:
        # The Agno table may not exist yet, or the file may be locked; a
        # turn without memories is better than a failed turn.
        logger.warning("Approved memories could not be read; continuing without them")
        return []
    links = {link.memory_id: link for link in db.scalars(select(MemoryLink))}
    out = []
    for record in records:
        link = links.get(record.memory_id)
        scope = scope_mod.stored_scope(link.scope) if link is not None else scope_mod.empty_scope()
        out.append(
            {
                "kind": "memory",
                "id": record.memory_id,
                "version": record.version,
                "title": _memory_title(record.memory),
                "text": record.memory,
                "topics": list(record.topics),
                "scope": scope,
                "recency": record.version,
                "important": False,
            }
        )
    return out


def _best_practice_candidates(db: Session) -> list[dict[str, Any]]:
    rows = db.execute(
        select(BestPractice, BestPracticeVersion)
        .join(
            BestPracticeVersion,
            (BestPracticeVersion.best_practice_id == BestPractice.id)
            & (BestPracticeVersion.version == BestPractice.current_version),
        )
        .where(BestPractice.enabled.is_(True))
    ).all()
    out = []
    for row, version in rows:
        rules = [str(r) for r in version.rules or []]
        text = "\n".join(f"- {r}" for r in rules) if rules else version.body
        if version.body and rules and version.body.strip() != " ".join(rules):
            text = f"{version.body}\n{text}"
        evidence = version.evidence if isinstance(version.evidence, Mapping) else {}
        out.append(
            {
                "kind": "best_practice",
                "id": row.id,
                "version": version.version,
                "title": row.title,
                "text": text,
                "rules": rules,
                "scope": scope_mod.stored_scope(row.scope),
                "recency": int(row.updated_at.timestamp()) if row.updated_at else 0,
                "important": bool(evidence.get("important")),
            }
        )
    return out


def _render(item: Mapping[str, Any]) -> str:
    """The text an item costs in the context (what context.py prints)."""
    label = "Best practice" if item["kind"] == "best_practice" else "Memory"
    version = f" v{item['version']}" if item["kind"] == "best_practice" else ""
    where = scope_mod.describe(item["scope"])
    return f"{label} '{item['title']}'{version} [{where}]\n{item['text']}"


def select_applicable(
    db: Session,
    symbol: str | None,
    exchange: str | None,
    timeframe: str | Sequence[str] | None,
    task_tags: Iterable[str] | None,
    budget: int = DEFAULT_BUDGET,
    *,
    memory_store: MemoryStore | None = None,
) -> Applicable:
    """The approved knowledge for a turn, ranked and fitted into ``budget`` tokens.

    ``timeframe`` may be one code or several (the chart timeframe and the
    top-down stack): a weekly rule applies to a daily chart whose stack
    includes W.
    """
    timeframes = [timeframe] if isinstance(timeframe, str) else list(timeframe or [])
    tags = sorted({str(t) for t in task_tags or []})
    specific = [t for t in tags if t != GENERAL_TAG]
    result = Applicable(
        prefs=_prefs_summary(get_analysis_prefs(db)), task_tags=tags, budget=max(0, budget)
    )
    ranked: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for item in [*_best_practice_candidates(db), *_memory_candidates(db, memory_store)]:
        score = scope_mod.match_score(
            item["scope"],
            symbol=symbol,
            exchange=exchange,
            timeframes=timeframes,
            task_tags=specific,
            tags_filter=bool(specific) and GENERAL_TAG not in tags,
        )
        if score is None:
            continue
        if item["important"]:
            score += IMPORTANT_BONUS
        item["score"] = score
        item["rendered"] = _render(item)
        item["tokens"] = estimate_tokens(item["rendered"])
        ranked.append(((-score, -int(item["recency"]), item["kind"], item["id"]), item))
    ranked.sort(key=lambda pair: pair[0])
    for _, item in ranked:
        if result.tokens_used + item["tokens"] > result.budget:
            result.skipped.append({"kind": item["kind"], "id": item["id"], "reason": "budget"})
            continue
        result.tokens_used += item["tokens"]
        public = {k: v for k, v in item.items() if k not in ("recency",)}
        target = result.best_practices if item["kind"] == "best_practice" else result.memories
        target.append(public)
    return result
