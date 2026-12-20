"""The ChatGPT plan provider: Sign in with ChatGPT bearer, plan request rules.

A plan model is addressed by its slug at ``POST https://api.openai.com/v1/responses``
with the signed-in access token as the bearer (docs/phase0-research.md b3).
OpenAI's preview limitations for plan usage refuse parts of what an SDK sends,
so every request body goes through :func:`enforce` in the guarded transport,
the last step before the bytes leave:

* ``store`` false and ``stream`` true; a request that was not streamed is
  refused, because plan models answer only streamed requests;
* system and developer text moved into ``instructions``, never sent as input
  items;
* ``previous_response_id`` and every field in :data:`UNSUPPORTED_FIELDS`
  dropped. This set is the ONE place to add a field the preview rejects
  (a rejection comes back as ``subscription_sharing_unsupported_capability``);
* function tools only;
* audio refused;
* ``include`` kept only for ``reasoning.encrypted_content``, and reasoning
  input items kept only when they carry ``encrypted_content``. Agno asks for
  encrypted reasoning on gpt-5, o3 and o4-mini slugs whenever ``store`` is
  false and replays it on later turns; that is the one way a stateless
  request can carry reasoning forward. A reasoning item without it points at
  server state that ``store: false`` never kept, so it is dropped.

Only the ``Authorization: Bearer`` header identifies the caller: no account id,
originator, OpenAI organisation or OpenAI project header is sent (the OpenAI
SDK adds the last two from ``OPENAI_ORG_ID`` and ``OPENAI_PROJECT_ID``), and
no other product's identity is borrowed.

A plan 403 means the plan will not run this model or capability, not that the
sign-in was revoked, so only a 401 counts as an auth failure for the plan
(see ``TransportPolicy.auth_statuses``).

The shaping logic follows OpenAlgo's services/agent/chatgpt_plan.py
(``enforce``; AGPL-3.0, like this project). It is rewritten for an httpx
transport under Agno's OpenAIResponses instead of LiteLLM.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any, Final

import httpx

from app.services.llm import bridge
from app.services.llm.base import PROVIDER_LABELS, PROVIDER_PLAN
from app.services.llm.errors import CredentialUnavailableError, PlanRequestError
from app.services.llm.listing import parse_plan_models
from app.services.llm.responses_provider import ResponsesProvider
from app.services.llm.transport import Credential, TransportPolicy

logger = logging.getLogger(__name__)

UNSUPPORTED_FIELDS: Final = frozenset(
    {
        "background",
        "conversation",
        "max_output_tokens",
        "max_tool_calls",
        "metadata",
        "moderation",
        "multi_agent",
        "previous_response_id",
        "prompt",
        "prompt_cache_retention",
        "safety_identifier",
        "service_tier",
        "temperature",
        "top_logprobs",
        "top_p",
        "truncation",
        "user",
    }
)
TOOL_TYPES: Final = frozenset({"function"})
AUDIO_TYPES: Final = frozenset({"input_audio", "audio", "output_audio"})
INSTRUCTION_ROLES: Final = frozenset({"system", "developer"})
_TEXT_TYPES: Final = frozenset({"input_text", "text"})
# Headers that would identify another product, account or API project; never
# sent with the plan bearer.
STRIPPED_HEADERS: Final = frozenset(
    {"chatgpt-account-id", "originator", "openai-organization", "openai-project"}
)
# The only ``include`` value a plan request keeps (see the module docstring).
ALLOWED_INCLUDES: Final = frozenset({"reasoning.encrypted_content"})

AUDIO_SENTENCE: Final = (
    "A ChatGPT plan cannot take audio. Remove the audio, or use the OpenAI API key provider."
)
STREAM_ONLY_SENTENCE: Final = "A ChatGPT plan answers only streamed requests."
NOT_SIGNED_IN_SENTENCE: Final = (
    "Not signed in with ChatGPT. Use Sign in with ChatGPT on the Settings page."
)
_UNREADABLE: Final = "Trading Copilot could not prepare this ChatGPT plan request."


def _instruction_text(item: Mapping[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise PlanRequestError(_UNREADABLE)
    texts: list[str] = []
    for part in content:
        if (
            not isinstance(part, Mapping)
            or part.get("type") not in _TEXT_TYPES
            or not isinstance(part.get("text"), str)
        ):
            raise PlanRequestError(_UNREADABLE)
        texts.append(part["text"])
    return "\n\n".join(texts)


def _is_instruction(item: Mapping[str, Any]) -> bool:
    return item.get("role") in INSTRUCTION_ROLES and item.get("type", "message") == "message"


def _has_audio(item: Mapping[str, Any]) -> bool:
    if item.get("type") in AUDIO_TYPES:
        return True
    content = item.get("content")
    return isinstance(content, list) and any(
        isinstance(part, Mapping) and part.get("type") in AUDIO_TYPES for part in content
    )


def _is_replayable(item: Mapping[str, Any]) -> bool:
    """False for a reasoning item that a stateless request cannot resolve."""
    if item.get("type") != "reasoning":
        return True
    encrypted = item.get("encrypted_content")
    return isinstance(encrypted, str) and bool(encrypted)


def _includes(raw: Any) -> list[str]:
    if not isinstance(raw, list) or not all(isinstance(value, str) for value in raw):
        raise PlanRequestError(_UNREADABLE)
    kept = [value for value in dict.fromkeys(raw) if value in ALLOWED_INCLUDES]
    if len(kept) != len(set(raw)):
        logger.warning("A ChatGPT plan request dropped include values it cannot use")
    return kept


def _input_items(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        return [{"type": "message", "role": "user", "content": raw}]
    if not isinstance(raw, list) or not all(isinstance(item, Mapping) for item in raw):
        raise PlanRequestError(_UNREADABLE)
    return [dict(item) for item in raw]


def _function_tools(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise PlanRequestError(_UNREADABLE)
    kept: list[dict[str, Any]] = []
    for tool in raw:
        if not isinstance(tool, Mapping):
            raise PlanRequestError(_UNREADABLE)
        nested = tool.get("function")
        if tool.get("type") == "function" and isinstance(nested, Mapping):
            # Chat Completions shape; the Responses API wants it flat.
            tool = {"type": "function", **nested}
        if tool.get("type") in TOOL_TYPES:
            kept.append(dict(tool))
        else:
            logger.warning("A ChatGPT plan request dropped a %s tool", tool.get("type"))
    return kept


def enforce(body: Mapping[str, Any]) -> dict[str, Any]:
    """Hold one Responses request body to the plan rules. ``body`` is not changed.

    Raises:
        PlanRequestError: the input carries audio, or the body is not a
            Responses request this module understands.
    """
    if not isinstance(body, Mapping):
        raise PlanRequestError(_UNREADABLE)
    shaped = {key: value for key, value in body.items() if key not in UNSUPPORTED_FIELDS}

    items = _input_items(shaped.get("input", []))
    if any(_has_audio(item) for item in items):
        raise PlanRequestError(AUDIO_SENTENCE)
    modalities = shaped.get("modalities")
    if "audio" in shaped or (isinstance(modalities, list) and "audio" in modalities):
        raise PlanRequestError(AUDIO_SENTENCE)

    existing = shaped.get("instructions")
    if existing is not None and not isinstance(existing, str):
        raise PlanRequestError(_UNREADABLE)
    instructions = [existing] if existing else []
    kept: list[dict[str, Any]] = []
    for item in items:
        if _is_instruction(item):
            instructions.append(_instruction_text(item))
        elif _is_replayable(item):
            kept.append(item)
        else:
            logger.debug("A ChatGPT plan request dropped a reasoning item without its content")
    shaped["input"] = kept
    joined = "\n\n".join(text for text in instructions if text)
    if joined:
        shaped["instructions"] = joined
    else:
        shaped.pop("instructions", None)

    if "tools" in shaped:
        tools = _function_tools(shaped["tools"])
        if tools:
            shaped["tools"] = tools
        else:
            for key in ("tools", "tool_choice", "parallel_tool_calls"):
                shaped.pop(key, None)

    if "include" in shaped:
        includes = _includes(shaped["include"])
        if includes:
            shaped["include"] = includes
        else:
            shaped.pop("include")

    shaped["store"] = False
    shaped["stream"] = True
    return shaped


PLAN_POLICY: Final = TransportPolicy(
    label=PROVIDER_LABELS[PROVIDER_PLAN],
    not_signed_in_message=NOT_SIGNED_IN_SENTENCE,
    shaper=enforce,
    streaming_only=True,
    stream_only_message=STREAM_ONLY_SENTENCE,
    strip_headers=STRIPPED_HEADERS,
    auth_statuses=frozenset({401}),
    plan_errors=True,
)


async def plan_access_token() -> str | None:
    """The current plan access token, or None when not signed in.

    Imported lazily and defensively: Sign in with ChatGPT lives in
    app/services/llm/oauth/, and the provider layer must keep working (as "not
    signed in") if that module is missing or fails.

    Raises:
        CredentialUnavailableError: Signed in, but the token cannot be renewed
            right now (the transport answers 503, so nothing falls back).
    """
    try:
        from app.services.llm import oauth
    except ImportError:
        return None
    getter = getattr(oauth, "get_access_token", None)
    if getter is None:
        return None
    try:
        token = await getter()
    except oauth.TransientAuthError as exc:
        raise CredentialUnavailableError(str(exc)) from None
    return token if isinstance(token, str) and token else None


def plan_ready() -> bool:
    """True while a sign-in with plan usage is saved (no network work)."""
    try:
        from app.services.llm import oauth
    except ImportError:
        return False
    ready = getattr(oauth, "plan_ready", None)
    return bool(ready()) if ready is not None else False


class PlanCredential:
    """Reads the plan token for every request, refreshed by the oauth module."""

    def get(self) -> str | None:
        return bridge.run_sync(plan_access_token)

    async def aget(self) -> str | None:
        return await plan_access_token()

    async def apresent(self) -> bool:
        """Whether the plan is set up, without renewing anything.

        Availability must not depend on a renewal succeeding: a short outage
        at the issuer would otherwise drop the plan from the candidates and
        quietly move every run to the paid API key.
        """
        # The first call may read the database; keep it off the event loop.
        return await asyncio.to_thread(plan_ready)

    def __deepcopy__(self, memo: dict[int, Any]) -> PlanCredential:
        return self


class ChatGptPlanProvider(ResponsesProvider):
    """The main provider: models on the user's ChatGPT plan."""

    def __init__(
        self,
        *,
        credential: Credential | None = None,
        sync_inner: httpx.BaseTransport | None = None,
        async_inner: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # ``credential`` is injectable for tests; production reads the token
        # from Sign in with ChatGPT on every request.
        super().__init__(
            name=PROVIDER_PLAN,
            credential=credential or PlanCredential(),
            policy=PLAN_POLICY,
            parser=parse_plan_models,
            sync_inner=sync_inner,
            async_inner=async_inner,
        )
