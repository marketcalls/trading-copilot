"""The curated capability table (app/data/model_capabilities.json).

Neither model list says what a model can do: the plan's ``/v1/models`` answer
has slug, display name and visibility only, and the API's has id and created.
Capabilities therefore come from a small curated table seeded from LiteLLM's
MIT-licensed registry (scripts/seed_model_capabilities.py) and are tri-state:
True, False or None for unknown. A slug the table does not know is offered
with unknown capabilities, never with a guess borrowed from a similar name.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

logger = logging.getLogger(__name__)

DATA_FILE: Final = Path(__file__).resolve().parents[2] / "data" / "model_capabilities.json"


@dataclass(frozen=True, slots=True)
class Capabilities:
    supports_vision: bool | None = None
    supports_tools: bool | None = None
    supports_reasoning: bool | None = None
    context_length: int | None = None

    @property
    def known(self) -> bool:
        return any(
            value is not None
            for value in (
                self.supports_vision,
                self.supports_tools,
                self.supports_reasoning,
                self.context_length,
            )
        )


UNKNOWN: Final = Capabilities()


def _tri(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _context(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def parse_table(data: Any) -> dict[str, dict[str, Capabilities]]:
    """Provider name to slug to Capabilities. Keys starting with ``_`` are notes."""
    table: dict[str, dict[str, Capabilities]] = {}
    if not isinstance(data, dict):
        return table
    for provider, entries in data.items():
        if provider.startswith("_") or not isinstance(entries, dict):
            continue
        table[provider] = {
            slug: Capabilities(
                supports_vision=_tri(entry.get("supports_vision")),
                supports_tools=_tri(entry.get("supports_tools")),
                supports_reasoning=_tri(entry.get("supports_reasoning")),
                context_length=_context(entry.get("context_length")),
            )
            for slug, entry in entries.items()
            if isinstance(slug, str) and isinstance(entry, dict)
        }
    return table


@lru_cache(maxsize=1)
def curated_table() -> dict[str, dict[str, Capabilities]]:
    """The table from disk, read once. A broken file means everything is unknown."""
    try:
        return parse_table(json.loads(DATA_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        logger.exception("The curated model capability table could not be read")
        return {}


def lookup(provider: str, slug: str) -> Capabilities | None:
    """Curated capabilities for an exact slug, or None when the table has no entry."""
    return curated_table().get(provider, {}).get(slug)
