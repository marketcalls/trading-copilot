"""Server-sent events of a chat turn: names, payload shapes and wire format.

Event order for a normal turn::

    start -> (delta | tool_start -> tool_end -> [block | annotations |
    chart_changed | lesson]* | warning)* -> [lesson]* -> done

``error`` ends a turn that failed (it replaces ``done``). ``start`` comes
again only if the run moved to the fallback provider after an auth refusal
(a ``warning`` with code ``provider_fallback`` precedes it).

``start`` and ``done`` of an Analyst or Research turn carry ``agent``
("analyst" or "research"); Reflection and Skill-builder turns carry
``route`` instead. The chat names the agent in the answer's header.
"""

from __future__ import annotations

import json
from typing import Any, Final

START: Final = "start"
DELTA: Final = "delta"
TOOL_START: Final = "tool_start"
TOOL_END: Final = "tool_end"
BLOCK: Final = "block"
ANNOTATIONS: Final = "annotations"
CHART_CHANGED: Final = "chart_changed"
WARNING: Final = "warning"
DONE: Final = "done"
ERROR: Final = "error"
# Phase 6: a lesson the turn created or extended {lesson_id, title, action}.
LESSON: Final = "lesson"
# Phase 6: the user message's image attachments {ids, sent_to_model}; comes
# after ``start`` (a no_vision warning follows when they were not sent).
ATTACHMENTS: Final = "attachments"
# Phase 7: a proposal a chat-routed Reflection run filed {id, kind, title}
# (app/agents/router.py); it waits for approval on the Learning page.
PROPOSAL: Final = "proposal"
# Phase 8: a skill version a chat-routed Skill-builder run drafted {skill_id,
# version, skill_version_id, title, kind}, and a replay it ran
# {skill_version_id, pass_rate, previous_pass_rate, ...} (app/agents/router.py).
SKILL_DRAFT: Final = "draft"
SKILL_REPLAY: Final = "replay"

EVENTS: Final[frozenset[str]] = frozenset(
    {
        START,
        DELTA,
        TOOL_START,
        TOOL_END,
        BLOCK,
        ANNOTATIONS,
        CHART_CHANGED,
        WARNING,
        DONE,
        ERROR,
        LESSON,
        ATTACHMENTS,
        PROPOSAL,
        SKILL_DRAFT,
        SKILL_REPLAY,
    }
)

# Error and warning codes the UI can act on.
NOT_SIGNED_IN: Final = "not_signed_in"
NO_MODELS: Final = "no_models"
CREDENTIAL_UNAVAILABLE: Final = "credential_unavailable"
PLAN_ERROR: Final = "plan_error"
MODEL_ERROR: Final = "model_error"
INVALID_REQUEST: Final = "invalid_request"
INTERNAL_ERROR: Final = "internal_error"
NO_VISION: Final = "no_vision"
# The browser held the image back, but the model can see images after all.
IMAGE_NOT_ATTACHED: Final = "image_not_attached"
PROVIDER_FALLBACK: Final = "provider_fallback"
TOOL_LIMIT: Final = "tool_limit"


def format_event(event: str, data: dict[str, Any]) -> str:
    """One SSE frame. JSON never contains a raw newline, so one data line suffices."""
    if event not in EVENTS:
        raise ValueError(f"unknown chat event {event!r}")
    body = json.dumps(data, separators=(",", ":"), allow_nan=False, default=str)
    return f"event: {event}\ndata: {body}\n\n"


def parse_stream(raw: str) -> list[tuple[str, dict[str, Any]]]:
    """Frames of an SSE body back into (event, data) pairs (tests and tools)."""
    events: list[tuple[str, dict[str, Any]]] = []
    for frame in raw.replace("\r\n", "\n").split("\n\n"):
        name, data = None, []
        for line in frame.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
        if name and data:
            events.append((name, json.loads("\n".join(data))))
    return events
