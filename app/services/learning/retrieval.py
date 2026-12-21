"""Which approved knowledge the Analyst applies on a turn: deterministic, no vector DB.

``select_applicable`` picks approved memories and enabled best practices
whose scope matches the turn (symbol, exchange, the chart timeframe and the
top-down stack, task tags), ranks them, and fits them into a token budget:

1. scope filter: a non-empty scope list must intersect the turn's values
   (scope.match_score). Task tags filter only when the turn has specific
   tags; a general analysis request ("analyse this chart") keeps tagged
   items, since a full analysis covers every task. A memory scoped to a
   symbol, exchange or timeframe is a standing preference: its chart scope
   filters it and its task tags only rank it (:func:`standing`);
2. rank: specificity score (symbol > timeframe > tag > exchange), then a
   bonus for a best practice backed by an important lesson, then recency
   of the last change, then id, so the same inputs always give the same
   order;
3. budget: no single item may take more than :data:`ITEM_SHARE` of the
   budget. A longer best practice is shortened deterministically (its rules
   first, as many as fit with "(N more rules)", then as much of the body as
   is left), so a valid best practice is never skipped forever just for its
   size; the Learning page warns when that happens (:func:`too_large`).
   Items are then added in rank order while their estimated tokens fit; an
   item that does not fit is skipped and smaller ones may still follow.
   The estimate is characters / 4, rounded up, which is close enough for
   English and keeps the context bounded.

Each applied item gets a short label ([B1], [M1] ...) that the context
prints and the brief cites, so the answer's ``applied`` record can tell
exactly which item a citation names (runner.cite_applied).

The current analysis_prefs always come along (they are not budgeted: the
tools use them on every call anyway). Each item carries its id and version
so the answer's ``applied`` record pins exactly what the model saw.

Persona scope (Phase 9): a best practice or memory with a ``persona_scope``
applies only to chats of that persona; an unscoped one is shared by every
persona. Without a persona (``persona_id=None``) only shared items apply.

Task tags are inferred from the user's message by keyword (infer_task_tags),
with the same vocabulary the Reflection agent uses for scopes
(scope.TASK_TAGS, enforced at import below).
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
# The most of the budget one item may take, and a floor for tiny budgets.
ITEM_SHARE: Final = 0.5
MIN_ITEM_TOKENS: Final = 150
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
# One vocabulary: a scope tag that retrieval cannot infer would never apply.
if set(TASK_KEYWORDS) != set(scope_mod.TASK_TAGS):  # pragma: no cover - a coding error
    raise RuntimeError("retrieval.TASK_KEYWORDS and scope.TASK_TAGS must name the same tags")

GENERAL_WORDS: Final[tuple[str, ...]] = (
    "analyse",
    "analyze",
    "analysis",
    "review",
    "overview",
    "structure",
    "outlook",
    "picture",
    "view",
    "overall",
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
                {
                    "id": m["id"],
                    "version": m["version"],
                    "title": m["title"],
                    "label": m.get("label"),
                }
                for m in self.memories
            ],
            "best_practices": [
                {
                    "id": b["id"],
                    "version": b["version"],
                    "title": b["title"],
                    "label": b.get("label"),
                }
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
                "persona_scope": link.persona_scope if link is not None else None,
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
        text = best_practice_text(version.body, rules)
        evidence = version.evidence if isinstance(version.evidence, Mapping) else {}
        out.append(
            {
                "kind": "best_practice",
                "id": row.id,
                "version": version.version,
                "title": row.title,
                "text": text,
                "rules": rules,
                "body": version.body,
                "scope": scope_mod.stored_scope(row.scope),
                "persona_scope": row.persona_scope,
                "recency": int(row.updated_at.timestamp()) if row.updated_at else 0,
                "important": bool(evidence.get("important")),
            }
        )
    return out


def standing(item: Mapping[str, Any]) -> bool:
    """Whether ``item`` is a standing preference that task tags must not filter out.

    A memory is a personal preference or habit ("always wants the 20 and 50
    EMA on daily charts"). When its scope names a symbol, exchange or
    timeframe, that chart scope is what narrows it: it applies to every
    analysis there, whatever the message asks about, and its task tags only
    rank it. A memory scoped by task tags alone keeps them as its filter
    (otherwise it would apply everywhere), and best practices, which are
    rules for one kind of task, keep the tag filter.
    """
    if item.get("kind") != "memory":
        return False
    item_scope = item.get("scope") or {}
    return any(item_scope.get(key) for key in ("symbols", "exchanges", "timeframes"))


def persona_matches(item_scope: str | None, persona_id: str | None) -> bool:
    """Whether an item with ``item_scope`` applies to a chat of ``persona_id``."""
    return item_scope is None or (persona_id is not None and item_scope == persona_id)


def best_practice_text(body: str | None, rules: Sequence[str]) -> str:
    """The body (when it says more than the rules) and one bullet per rule."""
    text = "\n".join(f"- {r}" for r in rules) if rules else (body or "")
    if body and rules and body.strip() != " ".join(rules):
        text = f"{body}\n{text}"
    return text


def item_cap(budget: int = DEFAULT_BUDGET) -> int:
    """The most tokens one applied item may take within ``budget``."""
    return min(budget, max(MIN_ITEM_TOKENS, int(budget * ITEM_SHARE)))


# A placeholder as long as any real label, so estimates never undercount.
_LABEL_PLACEHOLDER: Final = "[B00]"


def _header(item: Mapping[str, Any], label: str) -> str:
    kind = "Best practice" if item["kind"] == "best_practice" else "Memory"
    version = f" v{item['version']}" if item["kind"] == "best_practice" else ""
    where = scope_mod.describe(item["scope"])
    return f"{kind} {label} '{item['title']}'{version} [{where}]"


def _shorten(text: str, chars: int) -> str:
    if len(text) <= chars:
        return text
    cut = text[: max(0, chars - 3)].rsplit(" ", 1)[0]
    return (cut or text[: max(0, chars - 3)]).rstrip(" ,;:.") + "..."


def _fitted_text(item: Mapping[str, Any], header: str, cap: int) -> tuple[str, bool]:
    """The item's text within ``cap`` tokens, and whether it had to be shortened.

    A best practice keeps whole rules first (the checkable part), notes how
    many were left out, then fills what is left with the start of its body.
    """
    full = item["text"]
    if estimate_tokens(f"{header}\n{full}") <= cap:
        return full, False
    room = cap * 4 - len(header) - 1
    if item["kind"] != "best_practice":
        return _shorten(full, room), True
    rules: list[str] = list(item.get("rules") or [])
    kept: list[str] = []
    for index, rule in enumerate(rules):
        line = f"- {rule}"
        more = len(rules) - index - 1
        reserve = len(f"\n({more} more rules)") if more else 0
        if sum(len(k) + 1 for k in kept) + len(line) + reserve > room:
            break
        kept.append(line)
    if not kept and rules:
        # Not even one whole rule fits: the start of the first beats nothing.
        more = len(rules) - 1
        reserve = len(f"\n({more} more rules)") if more else 0
        kept.append(_shorten(f"- {rules[0]}", max(20, room - reserve)))
    lines = list(kept)
    if len(kept) < len(rules):
        lines.append(f"({len(rules) - len(kept)} more rules)")
    used = sum(len(line) + 1 for line in lines)
    body = str(item.get("body") or "").strip()
    if body and body != " ".join(rules) and room - used > 80:
        lines.insert(0, _shorten(body, room - used - 1))
    return "\n".join(lines), True


def _render(item: dict[str, Any], label: str, cap: int) -> str:
    """The text an item costs in the context (what context.py prints)."""
    header = _header(item, label)
    text, shortened = _fitted_text(item, header, cap)
    item["shortened"] = shortened
    return f"{header}\n{text}"


def too_large(title: str, body: str | None, rules: Sequence[str], scope: Mapping[str, Any]) -> bool:
    """Whether a best practice is too long to be applied in full (it is shortened)."""
    item = {
        "kind": "best_practice",
        "version": 99,
        "title": title,
        "scope": scope,
        "text": best_practice_text(body, list(rules)),
    }
    return estimate_tokens(f"{_header(item, _LABEL_PLACEHOLDER)}\n{item['text']}") > item_cap()


def select_applicable(
    db: Session,
    symbol: str | None,
    exchange: str | None,
    timeframe: str | Sequence[str] | None,
    task_tags: Iterable[str] | None,
    budget: int = DEFAULT_BUDGET,
    *,
    memory_store: MemoryStore | None = None,
    persona_id: str | None = None,
) -> Applicable:
    """The approved knowledge for a turn, ranked and fitted into ``budget`` tokens.

    ``timeframe`` may be one code or several (the chart timeframe and the
    top-down stack): a weekly rule applies to a daily chart whose stack
    includes W. ``persona_id`` is the chat's persona: items scoped to
    another persona are left out.
    """
    timeframes = [timeframe] if isinstance(timeframe, str) else list(timeframe or [])
    tags = sorted({str(t) for t in task_tags or []})
    specific = [t for t in tags if t != GENERAL_TAG]
    result = Applicable(
        prefs=_prefs_summary(get_analysis_prefs(db)), task_tags=tags, budget=max(0, budget)
    )
    cap = item_cap(result.budget)
    ranked: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for item in [*_best_practice_candidates(db), *_memory_candidates(db, memory_store)]:
        if not persona_matches(item.get("persona_scope"), persona_id):
            continue
        score = scope_mod.match_score(
            item["scope"],
            symbol=symbol,
            exchange=exchange,
            timeframes=timeframes,
            task_tags=specific,
            tags_filter=bool(specific) and GENERAL_TAG not in tags and not standing(item),
        )
        if score is None:
            continue
        if item["important"]:
            score += IMPORTANT_BONUS
        item["score"] = score
        item["rendered"] = _render(item, _LABEL_PLACEHOLDER, cap)
        item["tokens"] = estimate_tokens(item["rendered"])
        ranked.append(((-score, -int(item["recency"]), item["kind"], item["id"]), item))
    ranked.sort(key=lambda pair: pair[0])
    for _, item in ranked:
        if result.tokens_used + item["tokens"] > result.budget:
            result.skipped.append({"kind": item["kind"], "id": item["id"], "reason": "budget"})
            continue
        result.tokens_used += item["tokens"]
        public = {k: v for k, v in item.items() if k not in ("recency", "persona_scope")}
        target = result.best_practices if item["kind"] == "best_practice" else result.memories
        # Labels follow the final order, so [B1] is the best ranked practice.
        public["label"] = f"[{'B' if item['kind'] == 'best_practice' else 'M'}{len(target) + 1}]"
        public["rendered"] = _render(public, public["label"], cap)
        target.append(public)
    return result
