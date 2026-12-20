"""Parsing of the live model lists.

The two backends answer ``GET /v1/models`` in different shapes:

* ChatGPT plan: ``{"models": [{"slug", "display_name", "visibility", ...}]}``.
  Only ``visibility == "list"`` entries are offered, in the server's order
  (OpenAI's SIWC models-and-inference page; docs/phase0-research.md b3).
* API key: ``{"object": "list", "data": [{"id", "created", ...}]}``. That list
  also holds embedding, audio and image models, so only entries the curated
  table knows as chat models, or ids in a chat family, are kept. Its order is
  arbitrary, so the server order used for tie-breaks is newest ``created``
  first.

The logic follows OpenAlgo's services/agent/chatgpt_models.py
(parse_live_models; AGPL-3.0, like this project), adapted to both shapes.
"""

from __future__ import annotations

import re
from typing import Any, Final

from app.services.llm import capabilities
from app.services.llm.base import PROVIDER_KEY, ListedModel
from app.services.llm.errors import ModelListError

MAX_MODELS: Final = 200
MAX_DISPLAY_NAME: Final = 128
_SLUG: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")

# API ids outside the curated table are kept only in these families, and
# never when they carry a marker of a non-chat model.
_CHAT_FAMILY: Final = re.compile(r"^(?:gpt-|chatgpt-|o\d)")
_NON_CHAT_MARKERS: Final = (
    "embedding",
    "tts",
    "whisper",
    "transcribe",
    "audio",
    "realtime",
    "image",
    "dall-e",
    "moderation",
    "instruct",
    "search",
)

UNEXPECTED_SHAPE = "The model list came back in an unexpected form."


def valid_slug(value: Any) -> bool:
    return isinstance(value, str) and _SLUG.fullmatch(value) is not None


def _display_name(value: Any, slug: str) -> str:
    if isinstance(value, str) and 0 < len(value) <= MAX_DISPLAY_NAME and value.isprintable():
        return value
    return slug


def parse_plan_models(body: Any) -> list[ListedModel]:
    """Listed plan models, in server order, without duplicates."""
    rows = body.get("models") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        raise ModelListError(UNEXPECTED_SHAPE)
    seen: set[str] = set()
    models: list[ListedModel] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("visibility") != "list":
            continue
        slug = row.get("slug")
        if not valid_slug(slug) or slug in seen:
            continue
        seen.add(slug)
        models.append(
            ListedModel(
                slug=slug,
                display_name=_display_name(row.get("display_name"), slug),
                server_order=len(models),
            )
        )
        if len(models) >= MAX_MODELS:
            break
    return models


def _chat_capable(slug: str) -> bool:
    if capabilities.lookup(PROVIDER_KEY, slug) is not None:
        return True
    lowered = slug.lower()
    return bool(_CHAT_FAMILY.match(lowered)) and not any(m in lowered for m in _NON_CHAT_MARKERS)


def parse_api_models(body: Any) -> list[ListedModel]:
    """Chat models of an API key list, newest ``created`` first."""
    rows = body.get("data") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        raise ModelListError(UNEXPECTED_SHAPE)
    entries: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        slug = row.get("id")
        if not valid_slug(slug) or slug in entries or not _chat_capable(slug):
            continue
        created = row.get("created")
        entries[slug] = created if isinstance(created, int) and created > 0 else 0
    ordered = sorted(entries.items(), key=lambda item: (-item[1], item[0]))[:MAX_MODELS]
    return [
        ListedModel(slug=slug, display_name=slug, server_order=index)
        for index, (slug, _created) in enumerate(ordered)
    ]
