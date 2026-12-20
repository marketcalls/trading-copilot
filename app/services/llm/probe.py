"""Model checks: a short streamed text test and the image (vision) probe.

Whether the ChatGPT plan endpoint accepts ``input_image`` is unverified
(docs/phase0-research.md b3), and a capability table can be wrong for one
account. The image probe answers it per model: it generates a tiny PNG with a
solid colour square and one digit, drawn as seven segments so no font is
needed, asks the model for both, and passes only if both match. The challenge
is random per run, so a model cannot pass by guessing a fixed answer.

Both checks go through Agno with ``stream=True``, ``telemetry=False`` and
``store_media=False`` exactly as the agents will, so a pass here means the
real path works.
"""

from __future__ import annotations

import io
import logging
import re
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from PIL import Image as PILImage
from PIL import ImageDraw

from app.services.llm.base import ProbeOutcome, TestOutcome
from app.services.llm.errors import safe_message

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
DIGIT_WORDS: Final[dict[str, int]] = {
    word: number
    for number, word in enumerate(
        ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
    )
}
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

IMAGE_SIZE: Final = (176, 96)
SQUARE_BOX: Final = (8, 8, 88, 88)
DIGIT_BOX: Final = (112, 10, 160, 86)
STROKE: Final = 8

TEST_PROMPT: Final = "Reply with the single word: ready"
PROBE_PROMPT: Final = (
    "The image shows a square filled with one solid colour and a single digit. "
    "Reply with exactly two words and nothing else: the colour name of the square, "
    "then the digit written as a numeral."
)
FIRST_WORDS: Final = 12
MAX_ANSWER_CHARS: Final = 200


@dataclass(frozen=True, slots=True)
class Challenge:
    colour: str
    digit: int

    @property
    def expected(self) -> str:
        return f"{self.colour} {self.digit}"


def random_challenge() -> Challenge:
    return Challenge(colour=secrets.choice(sorted(COLOURS)), digit=secrets.randbelow(10))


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
    """A small PNG: the colour square on the left, the digit in black on the right."""
    if challenge.colour not in COLOURS or challenge.digit not in SEGMENTS:
        raise ValueError("unknown probe colour or digit")
    image = PILImage.new("RGB", IMAGE_SIZE, (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rectangle(SQUARE_BOX, fill=COLOURS[challenge.colour])
    boxes = _segment_boxes(DIGIT_BOX)
    for segment in SEGMENTS[challenge.digit]:
        draw.rectangle(boxes[segment], fill=(0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


_WORD = re.compile(r"[a-z]+|\d+")


def parse_answer(text: str) -> tuple[set[str], set[int]]:
    """Colour names and digits mentioned in a reply."""
    colours: set[str] = set()
    digits: set[int] = set()
    for token in _WORD.findall(text.lower()):
        if token in COLOURS:
            colours.add(token)
        elif token in COLOUR_SYNONYMS:
            colours.add(COLOUR_SYNONYMS[token])
        elif token.isdigit():
            if len(token) == 1:
                digits.add(int(token))
            else:
                digits.add(-1)  # "10" or "77" is not a single digit: never a pass
        elif token in DIGIT_WORDS:
            digits.add(DIGIT_WORDS[token])
    return colours, digits


def judge(challenge: Challenge, text: str) -> bool:
    """Pass only when exactly the right colour and exactly the right digit appear."""
    colours, digits = parse_answer(text)
    return colours == {challenge.colour} and digits == {challenge.digit}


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


async def run_text_test(provider: ResponsesProvider, slug: str) -> TestOutcome:
    """Stream a one-word reply through Agno; report latency and the first words."""
    model = provider.build_agno_model(slug)
    tap = model.copilot_wiring.tap if model.copilot_wiring else None
    try:
        streamed = await _stream(model, TEST_PROMPT, [])
    except Exception as exc:
        logger.warning("Model test for %s failed (%s)", slug, type(exc).__name__)
        return TestOutcome(
            ok=False,
            provider=provider.name,
            slug=slug,
            error=safe_message(exc) or "The model test failed.",
            auth_failed=bool(tap and tap.auth_failed),
        )
    ok = streamed.error is None and bool(streamed.text.strip())
    error = streamed.error
    if streamed.error is None and not ok:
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


async def run_image_probe(
    provider: ResponsesProvider, slug: str, challenge: Challenge | None = None
) -> ProbeOutcome:
    """Send the generated PNG and judge the answer.

    Result: ``passed`` when colour and digit match; ``failed`` when the model
    answered wrongly or the endpoint refused the image with a 4xx (other than
    an auth error); ``unknown`` when nothing definite was learnt (not signed
    in, network or server error).
    """
    challenge = challenge or random_challenge()
    model = provider.build_agno_model(slug)
    tap = model.copilot_wiring.tap if model.copilot_wiring else None
    now = datetime.now(UTC)
    try:
        streamed = await _stream(model, PROBE_PROMPT, [render_png(challenge)])
    except Exception as exc:
        logger.warning("Image probe for %s failed (%s)", slug, type(exc).__name__)
        return ProbeOutcome(
            provider=provider.name,
            slug=slug,
            result="unknown",
            probed_at=now,
            expected=challenge.expected,
            error=safe_message(exc) or "The image probe failed.",
        )
    answer = _first_words(streamed.text)
    if streamed.error is not None:
        status = tap.last_status if tap else None
        code = (tap.last_error_code if tap else None) or ""
        # A 4xx from the model endpoint means it refused the image. Our own
        # local refusals (copilot_*) and auth or rate limits say nothing
        # about vision.
        definite = (
            status is not None
            and 400 <= status < 500
            and status not in (401, 403, 429)
            and not code.startswith("copilot_")
        )
        return ProbeOutcome(
            provider=provider.name,
            slug=slug,
            result="failed" if definite else "unknown",
            probed_at=now,
            expected=challenge.expected,
            answer=answer,
            error=streamed.error,
        )
    passed = judge(challenge, streamed.text)
    return ProbeOutcome(
        provider=provider.name,
        slug=slug,
        result="passed" if passed else "failed",
        probed_at=now,
        expected=challenge.expected,
        answer=answer,
        error=None if passed else "The answer did not match the image.",
    )
