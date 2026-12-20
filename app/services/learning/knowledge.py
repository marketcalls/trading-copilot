"""A compact snapshot of what is already known, for the Reflection agent.

``existing_knowledge`` lists approved memories, best practices (enabled or
not, with their current rules), the analysis preferences with their bounds,
pending proposals and rejected fingerprints. The Reflection agent reads it
first so it does not propose what is already approved, waiting or
rejected. Every text in it is the user's or a model's, so the caller fences
it as data before it reaches a prompt.
"""

from __future__ import annotations

from typing import Any, Final

from sqlalchemy.orm import Session

from app.services.learning import best_practices, preferences, proposals
from app.services.learning import memory_store as memory_mod

MAX_ITEMS: Final = 100


def existing_knowledge(db: Session, store: memory_mod.MemoryStore | None) -> dict[str, Any]:
    memories: list[dict[str, Any]] = []
    if store is not None:
        memories = [
            {
                "id": m["id"],
                "memory": m["memory"],
                "topics": m["topics"],
                "scope": m["scope"],
            }
            for m in memory_mod.list_memories(db, store)[:MAX_ITEMS]
        ]
    practices = [
        {
            "id": p["id"],
            "title": p["title"],
            "version": p["current_version"],
            "enabled": p["enabled"],
            "scope": p["scope"],
            "rules": p["current"]["rules"],
        }
        for p in best_practices.list_best_practices(db)[:MAX_ITEMS]
    ]
    pending = [
        {"id": p.id, "kind": p.kind, "title": p.title, "fingerprint": p.fingerprint}
        for p in proposals.list_proposals(db, status="pending", limit=MAX_ITEMS)
    ]
    return {
        "memories": memories,
        "best_practices": practices,
        "analysis_preferences": preferences.describe_fields(db),
        "pending_proposals": pending,
        "rejected": proposals.rejected_fingerprints(db)[:MAX_ITEMS],
    }
