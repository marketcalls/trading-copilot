"""Seed app/data/model_capabilities.json from LiteLLM's MIT-licensed model registry.

Usage:
    uv run python scripts/seed_model_capabilities.py <path to model_prices_and_context_window*.json>

LiteLLM is not a dependency of this app (docs/phase0-research.md b5); its
registry is only read here, offline, as a source of capability facts. The
output keeps capability and context fields only and never any cost key: a plan
turn has no per-token price, and an API price copied here would be misleading.

Every capability is tri-state: true, false, or null for unknown. LiteLLM's own
``supports_*`` helpers turn a missing field into False, which is why this
script reads the raw entries instead.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parent.parent / "app" / "data" / "model_capabilities.json"
CHAT_MODES = frozenset({"chat", "responses"})
# Fine-tune ids and the container pseudo entry are not models a user selects.
SKIP_PREFIXES = ("ft:", "openai/")


def _tri(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _context(entry: dict[str, Any]) -> int | None:
    value = entry.get("max_input_tokens")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _caps(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "supports_vision": _tri(entry.get("supports_vision")),
        "supports_tools": _tri(entry.get("supports_function_calling")),
        "supports_reasoning": _tri(entry.get("supports_reasoning")),
        "context_length": _context(entry),
    }


def build(registry: dict[str, Any]) -> dict[str, Any]:
    plan: dict[str, Any] = {}
    api: dict[str, Any] = {}
    for key, entry in registry.items():
        if not isinstance(entry, dict):
            continue
        provider = entry.get("litellm_provider")
        if provider == "chatgpt" and key.startswith("chatgpt/"):
            plan[key.removeprefix("chatgpt/")] = _caps(entry)
        elif (
            provider == "openai"
            and entry.get("mode") in CHAT_MODES
            and not key.startswith(SKIP_PREFIXES)
        ):
            api[key] = _caps(entry)
    return {
        "_source": (
            "Seeded from LiteLLM's model_prices_and_context_window_backup.json "
            "(MIT License, Copyright (c) 2023 Berri AI) by scripts/seed_model_capabilities.py: "
            "entries with litellm_provider 'chatgpt' (plan models) and 'openai' chat or "
            "responses models (API key models). Capability fields only, never cost keys. "
            "true/false/null means supported/not supported/unknown."
        ),
        "_seeded_on": datetime.now(UTC).date().isoformat(),
        "chatgpt_plan": dict(sorted(plan.items())),
        "openai_key": dict(sorted(api.items())),
    }


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    registry = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    data = build(registry)
    OUT.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(
        f"Wrote {len(data['chatgpt_plan'])} plan and {len(data['openai_key'])} API models to {OUT}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
