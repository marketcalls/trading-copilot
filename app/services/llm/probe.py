"""Model checks: a short streamed text test, the image (vision) probe and a tool probe.

Whether the ChatGPT plan endpoint accepts ``input_image`` is unverified
(docs/phase0-research.md b3), and a capability table can be wrong for one
account. The image probe answers it per model: it generates a tiny PNG with a
solid colour square and a two-digit number, drawn as seven segments so no
font is needed, asks the model for both, and passes only if both match. The
challenge is random per run (5 colours times 90 numbers, so a model that
never sees the image passes by luck 1 time in 450), and an answer that says
the model cannot see an image is a definite failure.

A refusal (HTTP 4xx) of the image request is a definite "failed" only when
it is about the image: the error names an image, or a text-only control
request to the same model succeeds. Anything else (the model is not allowed
on this plan, an unrelated request field, a rate limit, a network error) is
"unknown" with the error kept as a note, so a single inconclusive run can
never switch images off for a model.

The tool probe forces one function call and checks that the model makes it,
so a model the capability table does not know can still qualify as the
automatic default (which needs tool calling).

The text and image checks go through Agno with ``stream=True``,
``telemetry=False`` and ``store_media=False`` exactly as the agents will, so
a pass here means the real path works. The tool probe sends one raw
Responses request through the same guarded transport and plan rules.
"""

from __future__ import annotations

import io
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal

from PIL import Image as PILImage
from PIL import ImageDraw

from app.services.llm import endpoints
from app.services.llm.base import ProbeOutcome, TestOutcome
from app.services.llm.errors import explain_failure, plan_error_sentence, safe_message
from app.services.llm.transport import CODE_UNAVAILABLE, ResponseTap, describe_error
from app.services.llm.usage_limit import code_from_text, is_limit_code

if TYPE_CHECKING:
    from app.services.llm.agno_model import GuardedResponses
    from app.services.llm.responses_provider import ResponsesProvider

logger = logging.getLogger(__name__)

COLOURS: Final[dict[str, tuple[int, int, int]]] = {
    "red": (220, 30, 30),
    "green": (20, 150, 50),
    "blue": (30, 70, 220),
    "yellow": (245, 205, 20),
    "purple": (130, 40, 170),
}
COLOUR_SYNONYMS: Final[dict[str, str]] = {"violet": "purple"}
# Seven-segment layout: a top, b top right, c bottom right, d bottom,
# e bottom left, f top left, g middle.
SEGMENTS: Final[dict[int, str]] = {
    0: "abcdef",
    1: "bc",
    2: "abged",
    3: "abgcd",
    4: "fgbc",
    5: "afgcd",
    6: "afgedc",
    7: "abc",
    8: "abcdefg",
    9: "abcdfg",
}
# Two digits, never a leading zero, so the numeral is unambiguous.
NUMBER_RANGE: Final = (10, 99)

IMAGE_SIZE: Final = (236, 96)
SQUARE_BOX: Final = (8, 8, 88, 88)
DIGIT_BOXES: Final = ((112, 10, 160, 86), (178, 10, 226, 86))
STROKE: Final = 8

TEST_PROMPT: Final = "Reply with the single word: ready"
# A plan sentence with its code and reset time is longer than a usual error line.
PLAN_ADVICE_LIMIT: Final = 600
PROBE_PROMPT: Final = (
    "The image shows a square filled with one solid colour and a two-digit number. "
    "Reply with exactly two words and nothing else: the colour name of the square, "
    "then the number written as numerals."
)
FIRST_WORDS: Final = 12
MAX_ANSWER_CHARS: Final = 200

# Answers that say the image never reached the model.
_CANNOT_SEE: Final = re.compile(
    r"\b(?:can ?not|can't|cannot|unable to|not able to|don't|do not|couldn't|could not)\s+"
    r"(?:see|view|read|access|open|process|display|look at)\b"
    r"|\bno image\b|\bnot see (?:an|any) image\b|\bwithout (?:an|the) image\b",
    re.IGNORECASE,
)
# Error text that says an image itself was refused.
_IMAGE_WORDS: Final = re.compile(r"input_image|\bimages?\b|\bvision\b", re.IGNORECASE)

TOOL_NAME: Final = "report_number"
TOOL_PROMPT: Final = "Call the function report_number with the number {number}."
MAX_TOOL_STREAM_BYTES: Final = 262_144

ProbeResult = Literal["passed", "failed", "unknown"]


@dataclass(frozen=True, slots=True)
class Challenge:
    colour: str
    number: int

    @property
    def expected(self) -> str:
        return f"{self.colour} {self.number}"


def random_challenge() -> Challenge:
    low, high = NUMBER_RANGE
    return Challenge(
        colour=secrets.choice(sorted(COLOURS)), number=low + secrets.randbelow(high - low + 1)
    )


def _segment_boxes(box: tuple[int, int, int, int]) -> dict[str, tuple[int, int, int, int]]:
    left, top, right, bottom = box
    middle = (top + bottom) // 2
    half = STROKE // 2
    return {
        "a": (left, top, right, top + STROKE),
        "b": (right - STROKE, top, right, middle + half),
        "c": (right - STROKE, middle - half, right, bottom),
        "d": (left, bottom - STROKE, right, bottom),
        "e": (left, middle - half, left + STROKE, bottom),
        "f": (left, top, left + STROKE, middle + half),
        "g": (left, middle - half, right, middle + half),
    }


def render_png(challenge: Challenge) -> bytes:
    """A small PNG: the colour square on the left, the number in black on the right."""
    low, high = NUMBER_RANGE
    if challenge.colour not in COLOURS or not low <= challenge.number <= high:
        raise ValueError("unknown probe colour or number")
    image = PILImage.new("RGB", IMAGE_SIZE, (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rectangle(SQUARE_BOX, fill=COLOURS[challenge.colour])
    for box, digit in zip(DIGIT_BOXES, divmod(challenge.number, 10), strict=True):
        boxes = _segment_boxes(box)
        for segment in SEGMENTS[digit]:
            draw.rectangle(boxes[segment], fill=(0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


_WORD = re.compile(r"[a-z]+|\d+")


def parse_answer(text: str) -> tuple[set[str], set[int]]:
    """Colour names and numbers mentioned in a reply."""
    colours: set[str] = set()
    numbers: set[int] = set()
    for token in _WORD.findall(text.lower()):
        if token in COLOURS:
            colours.add(token)
        elif token in COLOUR_SYNONYMS:
            colours.add(COLOUR_SYNONYMS[token])
        elif token.isdigit():
            numbers.add(int(token))
    return colours, numbers


def says_cannot_see(text: str) -> bool:
    """True when the answer says the model got no image to look at."""
    return bool(_CANNOT_SEE.search(text))


def judge(challenge: Challenge, text: str) -> bool:
    """Pass only when exactly the right colour and exactly the right number appear."""
    colours, numbers = parse_answer(text)
    return colours == {challenge.colour} and numbers == {challenge.number}


@dataclass(slots=True)
class _Streamed:
    text: str
    first_token_ms: int | None
    total_ms: int
    error: str | None


async def _stream(model: GuardedResponses, prompt: str, images: list[bytes]) -> _Streamed:
    from agno.agent import Agent
    from agno.media import Image
    from agno.run.agent import RunEvent

    agent = Agent(
        model=model,
        stream=True,
        telemetry=False,
        store_media=False,
        markdown=False,
        instructions="You are a terse assistant used for a connectivity check.",
    )
    started = time.perf_counter()
    first: int | None = None
    parts: list[str] = []
    error: str | None = None
    media = [Image(content=data, mime_type="image/png") for data in images] or None
    async for event in agent.arun(prompt, images=media, stream=True):
        kind = getattr(event, "event", None)
        if kind == RunEvent.run_content.value:
            content = getattr(event, "content", None)
            if isinstance(content, str) and content:
                if first is None:
                    first = int((time.perf_counter() - started) * 1000)
                parts.append(content)
        elif kind == RunEvent.run_error.value:
            error = safe_message(getattr(event, "content", None) or "The model run failed.")
    total = int((time.perf_counter() - started) * 1000)
    return _Streamed(text="".join(parts), first_token_ms=first, total_ms=total, error=error)


def _first_words(text: str) -> str:
    return safe_message(" ".join(text.split()[:FIRST_WORDS]), limit=MAX_ANSWER_CHARS)


def _tap_of(model: GuardedResponses) -> ResponseTap | None:
    return model.copilot_wiring.tap if model.copilot_wiring else None


def _explained(provider: ResponsesProvider, tap: ResponseTap | None, error: str) -> str:
    """The error with the plan's advice when Agno dropped the error code.

    The usage limit (read from the tap, or implied by the upstream text) gets
    this app's own sentence instead of the upstream text, which is written
    for a developer ("Ask the user to ..."). Other plan codes keep the
    upstream text after the advice, since it names what was refused.
    """
    code = (tap.last_error_code if tap is not None else None) or code_from_text(error)
    status = tap.last_status if tap is not None else None
    if status is None and code is None:
        return error
    retry_at = tap.last_retry_at if tap is not None else None
    advice = explain_failure(
        status, code, None, plan=provider.policy.plan_errors, retry_at=retry_at
    )
    if is_limit_code(code) and plan_error_sentence(code) is not None:
        return safe_message(advice, limit=PLAN_ADVICE_LIMIT)
    if advice and advice != f"HTTP {status}" and advice not in error:
        return safe_message(f"{advice} ({error})")
    return error


async def run_text_test(provider: ResponsesProvider, slug: str) -> TestOutcome:
    """Stream a one-word reply through Agno; report latency and the first words."""
    model = provider.build_agno_model(slug)
    tap = _tap_of(model)
    try:
        streamed = await _stream(model, TEST_PROMPT, [])
    except Exception as exc:
        logger.warning("Model test for %s failed (%s)", slug, type(exc).__name__)
        return TestOutcome(
            ok=False,
            provider=provider.name,
            slug=slug,
            error=_explained(provider, tap, safe_message(exc) or "The model test failed."),
            auth_failed=bool(tap and tap.auth_failed),
        )
    ok = streamed.error is None and bool(streamed.text.strip())
    error = streamed.error
    if streamed.error is not None:
        error = _explained(provider, tap, streamed.error)
    elif not ok:
        error = "The model answered with no text."
    return TestOutcome(
        ok=ok,
        provider=provider.name,
        slug=slug,
        latency_ms=streamed.total_ms,
        first_token_ms=streamed.first_token_ms,
        first_words=_first_words(streamed.text),
        error=error,
        auth_failed=bool(tap and tap.auth_failed),
    )


def _refusal_is_about_image(status: int | None, code: str, error: str) -> bool | None:
    """True when a 4xx names the image, None when it may be about anything."""
    if status is None or not 400 <= status < 500 or status in (401, 403, 408, 429):
        return False
    if code.startswith("copilot_"):
        # Our own local refusals say nothing about the model's vision.
        return False
    if _IMAGE_WORDS.search(code) or _IMAGE_WORDS.search(error):
        return True
    return None


async def run_image_probe(
    provider: ResponsesProvider, slug: str, challenge: Challenge | None = None
) -> ProbeOutcome:
    """Send the generated PNG and judge the answer.

    Result: ``passed`` when colour and number match; ``failed`` when the
    model answered wrongly, said it cannot see an image, or the endpoint
    refused the image itself (see the module docstring); ``unknown`` when
    nothing definite was learnt.
    """
    challenge = challenge or random_challenge()
    model = provider.build_agno_model(slug)
    tap = _tap_of(model)
    now = datetime.now(UTC)

    def outcome(result: ProbeResult, *, answer: str = "", error: str | None = None) -> ProbeOutcome:
        return ProbeOutcome(
            provider=provider.name,
            slug=slug,
            result=result,
            probed_at=now,
            expected=challenge.expected,
            answer=answer,
            error=error,
        )

    try:
        streamed = await _stream(model, PROBE_PROMPT, [render_png(challenge)])
    except Exception as exc:
        logger.warning("Image probe for %s failed (%s)", slug, type(exc).__name__)
        return outcome("unknown", error=safe_message(exc) or "The image probe failed.")
    answer = _first_words(streamed.text)
    if streamed.error is not None:
        status = tap.last_status if tap else None
        code = (tap.last_error_code if tap else None) or ""
        error = _explained(provider, tap, streamed.error)
        about_image = _refusal_is_about_image(status, code, streamed.error)
        if about_image is None:
            # A 4xx that may have any cause: ask the same model for text only.
            # If that works, the image is what was refused.
            control = await run_text_test(provider, slug)
            if control.ok:
                return outcome(
                    "failed",
                    answer=answer,
                    error=f"{error} A text-only request to the same model worked.",
                )
            return outcome(
                "unknown",
                answer=answer,
                error=f"{error} A text-only request failed too, so this says nothing about images.",
            )
        return outcome("failed" if about_image else "unknown", answer=answer, error=error)
    if judge(challenge, streamed.text):
        return outcome("passed", answer=answer)
    if says_cannot_see(streamed.text):
        return outcome("failed", answer=answer, error="The model said it could not see an image.")
    return outcome("failed", answer=answer, error="The answer did not match the image.")


# Tool calling.


@dataclass(frozen=True, slots=True)
class ToolProbeOutcome:
    provider: str
    slug: str
    result: ProbeResult
    note: str = ""


def tool_probe_body(slug: str, number: int) -> dict[str, Any]:
    """One streamed request that forces a single function call."""
    return {
        "model": slug,
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": TOOL_PROMPT.format(number=number)}],
            }
        ],
        "tools": [
            {
                "type": "function",
                "name": TOOL_NAME,
                "description": "Report one whole number.",
                "parameters": {
                    "type": "object",
                    "properties": {"number": {"type": "integer"}},
                    "required": ["number"],
                    "additionalProperties": False,
                },
            }
        ],
        "tool_choice": {"type": "function", "name": TOOL_NAME},
        "stream": True,
        "store": False,
    }


def _function_calls(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Function call items carried by one stream event."""
    kind = event.get("type")
    if kind == "response.output_item.done":
        item = event.get("item")
        return [item] if isinstance(item, dict) and item.get("type") == "function_call" else []
    if kind == "response.completed":
        response = event.get("response")
        output = response.get("output") if isinstance(response, dict) else None
        return [
            item
            for item in (output if isinstance(output, list) else [])
            if isinstance(item, dict) and item.get("type") == "function_call"
        ]
    return []


async def run_tool_probe(provider: ResponsesProvider, slug: str) -> ToolProbeOutcome:
    """Force a call of one function tool and check that the model makes it.

    ``passed`` when a call of the tool comes back; ``failed`` when the
    response completes without one although the call was forced; ``unknown``
    on any error, which never changes what is recorded about the model.
    """
    number = 100 + secrets.randbelow(900)
    tap = provider.new_tap()

    def outcome(result: ProbeResult, note: str = "") -> ToolProbeOutcome:
        return ToolProbeOutcome(provider=provider.name, slug=slug, result=result, note=note)

    called = False
    completed = False
    size = 0
    try:
        async with (
            provider.guarded_client(tap) as client,
            client.stream(
                "POST",
                endpoints.responses_url(),
                json=tool_probe_body(slug, number),
                headers={"Accept": "text/event-stream"},
            ) as response,
        ):
            if response.status_code != 200:
                await response.aread()
                if response.headers.get("x-copilot-refused") == CODE_UNAVAILABLE:
                    return outcome("unknown", describe_error(response))
                return outcome(
                    "unknown", describe_error(response, plan=provider.policy.plan_errors)
                )
            async for line in response.aiter_lines():
                size += len(line)
                if size > MAX_TOOL_STREAM_BYTES:
                    return outcome("unknown", "The tool test answer was too large.")
                if not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if any(call.get("name") == TOOL_NAME for call in _function_calls(event)):
                    called = True
                if event.get("type") == "response.completed":
                    completed = True
                elif event.get("type") in ("response.failed", "error"):
                    return outcome("unknown", "The tool test response failed.")
    except Exception as exc:
        logger.warning("Tool probe for %s failed (%s)", slug, type(exc).__name__)
        return outcome("unknown", safe_message(exc) or "The tool test failed.")
    if called:
        return outcome("passed", "The model made the forced function call.")
    if completed:
        return outcome("failed", "The model answered without the forced function call.")
    return outcome("unknown", "The tool test answer ended early.")
