"""The image probe and the text test, against the fake Responses server."""

from __future__ import annotations

import asyncio
import io
from typing import Any

import pytest
from PIL import Image as PILImage

from app.services.llm import probe
from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from tests.fakes.fake_responses import (
    IMAGE_REFUSED_CODE,
    FakeResponses,
    Reply,
    StaticCredential,
    error,
    input_images,
    text,
)

TOKEN = "fake-plan-token-probe"


def _provider(fake: FakeResponses, token: str | None = TOKEN) -> ChatGptPlanProvider:
    return ChatGptPlanProvider(
        credential=StaticCredential(token), async_inner=fake.async_transport()
    )


def _seeing_model(seen: list[bytes]) -> Any:
    """A scripted model that 'reads' the image: the colour of the square's centre."""

    def answer(body: dict[str, Any]) -> Reply:
        images = input_images(body)
        seen.extend(images)
        picture = PILImage.open(io.BytesIO(images[0])).convert("RGB")
        left, top, right, bottom = probe.SQUARE_BOX
        pixel = picture.getpixel(((left + right) // 2, (top + bottom) // 2))
        colour = next(name for name, rgb in probe.COLOURS.items() if rgb == pixel)
        return text(colour.capitalize(), " 7")

    return answer


# The image itself.


@pytest.mark.parametrize("colour", sorted(probe.COLOURS))
def test_png_has_the_colour_square_and_a_digit(colour: str) -> None:
    data = probe.render_png(probe.Challenge(colour, 8))
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(data) < 4096  # tiny
    picture = PILImage.open(io.BytesIO(data)).convert("RGB")
    assert picture.size == probe.IMAGE_SIZE
    assert picture.getpixel((40, 40)) == probe.COLOURS[colour]
    left, top, right, _bottom = probe.DIGIT_BOX
    assert picture.getpixel(((left + right) // 2, top + 2)) == (0, 0, 0)  # segment a of 8


def test_digits_render_differently() -> None:
    images = {probe.render_png(probe.Challenge("red", d)) for d in range(10)}
    assert len(images) == 10


def test_render_refuses_unknown_values() -> None:
    with pytest.raises(ValueError):
        probe.render_png(probe.Challenge("teal", 1))


def test_random_challenge_is_valid() -> None:
    for _ in range(20):
        challenge = probe.random_challenge()
        assert challenge.colour in probe.COLOURS and 0 <= challenge.digit <= 9


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("red 7", True),
        ("Red, 7.", True),
        ("RED seven", True),
        ("The square is red and the digit is 7", True),
        ("blue 7", False),
        ("red 1", False),
        ("red 77", False),
        ("red or blue 7", False),
        ("red 7 or 1", False),
        ("7", False),
        ("red", False),
        ("", False),
    ],
)
def test_judge(answer: str, expected: bool) -> None:
    assert probe.judge(probe.Challenge("red", 7), answer) is expected


def test_judge_accepts_violet_for_purple() -> None:
    assert probe.judge(probe.Challenge("purple", 2), "violet 2")


# Against the fake.


def test_image_probe_passes_when_the_model_reads_the_image() -> None:
    fake = FakeResponses()
    seen: list[bytes] = []
    fake.queue(_seeing_model(seen))
    challenge = probe.Challenge("green", 7)
    outcome = asyncio.run(_provider(fake).probe_image("plan-alpha", challenge))
    assert outcome.result == "passed", outcome
    assert outcome.expected == "green 7" and outcome.answer == "Green 7"
    assert outcome.error is None
    assert seen and seen[0] == probe.render_png(challenge)
    sent = fake.bodies()[0]
    assert sent["store"] is False and sent["stream"] is True
    parts = sent["input"][0]["content"]
    assert any(p["type"] == "input_image" for p in parts)
    assert any(p.get("text") == probe.PROBE_PROMPT for p in parts)


def test_image_probe_fails_on_a_wrong_answer() -> None:
    fake = FakeResponses()
    fake.queue(text("blue 3"))
    outcome = asyncio.run(_provider(fake).probe_image("plan-alpha", probe.Challenge("red", 7)))
    assert outcome.result == "failed"
    assert outcome.answer == "blue 3" and outcome.error


def test_image_probe_fails_when_the_endpoint_rejects_images() -> None:
    fake = FakeResponses(accept_images=False)
    outcome = asyncio.run(_provider(fake).probe_image("plan-alpha", probe.Challenge("red", 7)))
    assert outcome.result == "failed"
    assert outcome.error and "Images are not supported" in outcome.error
    assert fake.requests and fake.requests[0].path.endswith("/responses")


def test_image_probe_is_unknown_when_not_signed_in() -> None:
    fake = FakeResponses()
    outcome = asyncio.run(_provider(fake, None).probe_image("plan-alpha"))
    assert outcome.result == "unknown"
    assert fake.requests == []


@pytest.mark.parametrize("status", [401, 429, 500])
def test_image_probe_is_unknown_on_auth_limits_and_server_errors(status: int) -> None:
    fake = FakeResponses()
    fake.queue(*[error(status, "some_code")] * 3)
    outcome = asyncio.run(_provider(fake).probe_image("plan-alpha", probe.Challenge("red", 7)))
    assert outcome.result == "unknown"


def test_refused_code_is_the_plan_error() -> None:
    assert IMAGE_REFUSED_CODE == "subscription_sharing_unsupported_capability"


def test_text_test_reports_latency_and_first_words() -> None:
    fake = FakeResponses()
    words = " ".join(f"w{i}" for i in range(30))
    fake.queue(text("ready ", words))
    outcome = asyncio.run(_provider(fake).test_model("plan-alpha"))
    assert outcome.ok and outcome.error is None
    assert outcome.latency_ms is not None and outcome.first_token_ms is not None
    assert outcome.first_words.split()[0] == "ready"
    assert len(outcome.first_words.split()) == probe.FIRST_WORDS


def test_text_test_failure_is_reported_without_the_token() -> None:
    fake = FakeResponses(tokens={"not-ours"})
    outcome = asyncio.run(_provider(fake).test_model("plan-alpha"))
    assert not outcome.ok and outcome.auth_failed
    assert outcome.error and TOKEN not in outcome.error


def test_text_test_not_signed_in() -> None:
    outcome = asyncio.run(_provider(FakeResponses(), None).test_model("plan-alpha"))
    assert not outcome.ok and outcome.auth_failed
    assert outcome.error and "Sign in" in outcome.error
