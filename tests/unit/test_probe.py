"""The image probe, the tool probe and the text test, against the fake Responses server."""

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
    tool_call,
)

TOKEN = "fake-plan-token-probe"


def _provider(fake: FakeResponses, token: str | None = TOKEN) -> ChatGptPlanProvider:
    return ChatGptPlanProvider(
        credential=StaticCredential(token), async_inner=fake.async_transport()
    )


def _seeing_model(seen: list[bytes], number: int) -> Any:
    """A scripted model that 'reads' the image: the colour of the square's centre."""

    def answer(body: dict[str, Any]) -> Reply:
        images = input_images(body)
        seen.extend(images)
        picture = PILImage.open(io.BytesIO(images[0])).convert("RGB")
        left, top, right, bottom = probe.SQUARE_BOX
        pixel = picture.getpixel(((left + right) // 2, (top + bottom) // 2))
        colour = next(name for name, rgb in probe.COLOURS.items() if rgb == pixel)
        return text(colour.capitalize(), f" {number}")

    return answer


# The image itself.


@pytest.mark.parametrize("colour", sorted(probe.COLOURS))
def test_png_has_the_colour_square_and_two_digits(colour: str) -> None:
    data = probe.render_png(probe.Challenge(colour, 88))
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(data) < 4096  # tiny
    picture = PILImage.open(io.BytesIO(data)).convert("RGB")
    assert picture.size == probe.IMAGE_SIZE
    assert picture.getpixel((40, 40)) == probe.COLOURS[colour]
    for left, top, right, _bottom in probe.DIGIT_BOXES:
        assert picture.getpixel(((left + right) // 2, top + 2)) == (0, 0, 0)  # segment a of 8


def test_numbers_render_differently() -> None:
    images = {probe.render_png(probe.Challenge("red", n)) for n in range(10, 100)}
    assert len(images) == 90


@pytest.mark.parametrize("challenge", [("teal", 12), ("red", 9), ("red", 100), ("red", -5)])
def test_render_refuses_unknown_values(challenge: tuple[str, int]) -> None:
    with pytest.raises(ValueError):
        probe.render_png(probe.Challenge(*challenge))


def test_random_challenge_is_valid() -> None:
    low, high = probe.NUMBER_RANGE
    for _ in range(50):
        challenge = probe.random_challenge()
        assert challenge.colour in probe.COLOURS and low <= challenge.number <= high


def test_a_blind_guess_passes_rarely() -> None:
    # A model that never sees the image passes by luck at most 1 time in 450.
    low, high = probe.NUMBER_RANGE
    assert len(probe.COLOURS) * (high - low + 1) >= 450


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("red 47", True),
        ("Red, 47.", True),
        ("The square is red and the number is 47", True),
        ("blue 47", False),
        ("red 74", False),
        ("red 4 7", False),
        ("red 47 or 41", False),
        ("red or blue 47", False),
        ("47", False),
        ("red", False),
        ("", False),
    ],
)
def test_judge(answer: str, expected: bool) -> None:
    assert probe.judge(probe.Challenge("red", 47), answer) is expected


def test_judge_accepts_violet_for_purple() -> None:
    assert probe.judge(probe.Challenge("purple", 23), "violet 23")


@pytest.mark.parametrize(
    "answer",
    [
        "I cannot see any image.",
        "I can't view images, sorry.",
        "I'm unable to see the attachment.",
        "There is no image in your message.",
    ],
)
def test_says_cannot_see(answer: str) -> None:
    assert probe.says_cannot_see(answer)


def test_ordinary_answers_are_not_refusals() -> None:
    assert not probe.says_cannot_see("red 47")


# Against the fake.


def test_image_probe_passes_when_the_model_reads_the_image() -> None:
    fake = FakeResponses()
    seen: list[bytes] = []
    fake.queue(_seeing_model(seen, 72))
    challenge = probe.Challenge("green", 72)
    outcome = asyncio.run(_provider(fake).probe_image("plan-alpha", challenge))
    assert outcome.result == "passed", outcome
    assert outcome.expected == "green 72" and outcome.answer == "Green 72"
    assert outcome.error is None
    assert seen and seen[0] == probe.render_png(challenge)
    sent = fake.bodies()[0]
    assert sent["store"] is False and sent["stream"] is True
    parts = sent["input"][0]["content"]
    assert any(p["type"] == "input_image" for p in parts)
    assert any(p.get("text") == probe.PROBE_PROMPT for p in parts)


def test_image_probe_fails_on_a_wrong_answer() -> None:
    fake = FakeResponses()
    fake.queue(text("blue 31"))
    outcome = asyncio.run(_provider(fake).probe_image("plan-alpha", probe.Challenge("red", 47)))
    assert outcome.result == "failed"
    assert outcome.answer == "blue 31" and outcome.error


def test_image_probe_fails_when_the_model_says_it_cannot_see() -> None:
    fake = FakeResponses()
    fake.queue(text("I cannot see any image here."))
    outcome = asyncio.run(_provider(fake).probe_image("plan-alpha", probe.Challenge("red", 47)))
    assert outcome.result == "failed"
    assert outcome.error and "could not see" in outcome.error


def test_image_probe_fails_when_the_endpoint_rejects_images() -> None:
    fake = FakeResponses(accept_images=False)
    outcome = asyncio.run(_provider(fake).probe_image("plan-alpha", probe.Challenge("red", 47)))
    assert outcome.result == "failed"
    assert outcome.error and "Images are not supported" in outcome.error
    # The plan code is explained, not dropped.
    assert IMAGE_REFUSED_CODE in outcome.error
    assert fake.requests and fake.requests[0].path.endswith("/responses")


def test_unclear_refusal_with_a_working_text_request_is_a_failure() -> None:
    # A 400 that does not name the image: the control text request decides.
    fake = FakeResponses()
    fake.queue(error(400, IMAGE_REFUSED_CODE, "This request is not supported."), text("ready"))
    outcome = asyncio.run(_provider(fake).probe_image("plan-alpha", probe.Challenge("red", 47)))
    assert outcome.result == "failed", outcome
    assert outcome.error and "text-only request to the same model worked" in outcome.error
    bodies = fake.bodies()
    assert len(bodies) == 2 and input_images(bodies[0]) and not input_images(bodies[1])


def test_unclear_refusal_that_text_shares_is_unknown() -> None:
    # The plan refuses an unrelated request field for every request to this
    # slug: that says nothing about images.
    fake = FakeResponses()
    refusal = error(400, IMAGE_REFUSED_CODE, "Unsupported parameter: reasoning.")
    fake.queue(refusal, refusal)
    outcome = asyncio.run(_provider(fake).probe_image("plan-alpha", probe.Challenge("red", 47)))
    assert outcome.result == "unknown", outcome
    assert outcome.error and "says nothing about images" in outcome.error


def test_model_not_found_is_unknown_not_failed() -> None:
    fake = FakeResponses()
    missing = error(404, "model_not_found", "The model does not exist.")
    fake.queue(missing, missing)
    outcome = asyncio.run(_provider(fake).probe_image("plan-alpha", probe.Challenge("red", 47)))
    assert outcome.result == "unknown"


def test_image_probe_is_unknown_when_not_signed_in() -> None:
    fake = FakeResponses()
    outcome = asyncio.run(_provider(fake, None).probe_image("plan-alpha"))
    assert outcome.result == "unknown"
    assert fake.requests == []


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_image_probe_is_unknown_on_auth_limits_and_server_errors(status: int) -> None:
    fake = FakeResponses()
    fake.queue(*[error(status, "some_code")] * 3)
    outcome = asyncio.run(_provider(fake).probe_image("plan-alpha", probe.Challenge("red", 47)))
    assert outcome.result == "unknown"


def test_refused_code_is_the_plan_error() -> None:
    assert IMAGE_REFUSED_CODE == "subscription_sharing_unsupported_capability"


# The text test.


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


def test_text_test_explains_a_plan_error_code() -> None:
    fake = FakeResponses()
    fake.queue(*[error(429, "subscription_sharing_usage_limit_exceeded", "Slow down.")] * 3)
    outcome = asyncio.run(_provider(fake).test_model("plan-alpha"))
    assert not outcome.ok and not outcome.auth_failed
    assert outcome.error and "usage limit" in outcome.error
    assert "subscription_sharing_usage_limit_exceeded" in outcome.error


def test_plan_403_is_not_an_auth_failure_and_says_choose_another_model() -> None:
    fake = FakeResponses()
    fake.queue(error(403, "model_not_allowed", "Forbidden."))
    outcome = asyncio.run(_provider(fake).test_model("plan-alpha"))
    assert not outcome.ok and not outcome.auth_failed
    assert outcome.error and "Choose another model" in outcome.error


# The tool probe.


def test_tool_probe_passes_on_the_forced_call() -> None:
    fake = FakeResponses()
    fake.queue(tool_call(probe.TOOL_NAME, number=123))
    outcome = asyncio.run(_provider(fake).probe_tools("plan-alpha"))
    assert outcome.result == "passed", outcome
    body = fake.bodies()[0]
    assert body["tool_choice"] == {"type": "function", "name": probe.TOOL_NAME}
    assert [t["name"] for t in body["tools"]] == [probe.TOOL_NAME]
    assert body["store"] is False and body["stream"] is True
    assert fake.requests[0].bearer == TOKEN


def test_tool_probe_fails_when_the_model_answers_without_the_call() -> None:
    fake = FakeResponses()
    fake.queue(text("The number is 123."))
    outcome = asyncio.run(_provider(fake).probe_tools("plan-alpha"))
    assert outcome.result == "failed"


@pytest.mark.parametrize("status", [400, 401, 500])
def test_tool_probe_is_unknown_on_errors(status: int) -> None:
    fake = FakeResponses()
    fake.queue(*[error(status, "some_code")] * 3)
    outcome = asyncio.run(_provider(fake).probe_tools("plan-alpha"))
    assert outcome.result == "unknown"


def test_tool_probe_is_unknown_when_not_signed_in() -> None:
    fake = FakeResponses()
    outcome = asyncio.run(_provider(fake, None).probe_tools("plan-alpha"))
    assert outcome.result == "unknown"
    assert fake.requests == []
