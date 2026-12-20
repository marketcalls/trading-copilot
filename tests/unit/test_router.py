"""Deterministic routing: reflection requests to the Reflection agent, the rest to the Analyst."""

from __future__ import annotations

import pytest

from app.agents import router
from app.agents.router import Route


@pytest.mark.parametrize(
    "text",
    [
        "Reflect on what you learned",
        "reflect on what you learned today",
        "Please reflect on your recent learnings.",
        "Reflect on recent learnings",
        "turn your learnings into rules",
        "Turn what you learned into rules",
        "Can you turn the lessons into best practices?",
        "convert my corrections into rules please",
        "/reflect",
        "/reflect weekly only",
        "Generalise your lessons",
        "summarise your lessons into rules",
        "propose rules from my lessons",
        "build best practices from the corrections I made",
        "What have you learned so far? Write it up as rules.",
        # Plain requests that used to fall through to the Analyst.
        "what did you learn? turn it into rules",
        "Review your lessons and suggest rules",
        "reflect",
        "Reflect now.",
        "reflect on my corrections",
        "turn them into rules, the lessons I mean",
    ],
)
def test_reflection_requests_go_to_reflection(text: str) -> None:
    assert router.route(text) is Route.REFLECTION
    assert router.is_reflection_request(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "Analyse RELIANCE on the weekly chart",
        "Does the price reflect the news?",
        "Mark the balance zone on the daily",
        "Why did you draw that zone there?",
        "I learned that the zone was too wide",
        "Show me the rules for your trend classification",
        "Don't reflect, just analyse the chart",
        "No need to turn the lessons into rules yet",
        "Move the demand zone up to the wick cluster",
        "Review my last correction of the demand zone",
        # Everyday trading words: a price correction, a consolidating stock.
        "Will price consolidate before the correction?",
        "Does NIFTY consolidate after a correction?",
        "summarize the correction on the weekly chart",
        "Please reflect this correction on the daily chart",
        "Will NIFTY consolidate before more corrections?",
        "Is the stock likely to consolidate after the correction?",
        "Summarize the corrections in this downtrend",
        "summarize the last 3 corrections on the weekly chart",
        "Summarize recent feedback from analysts on RELIANCE",
        "Does the price reflect the correction?",
        "consolidate the lessons from this week",
    ],
)
def test_everything_else_goes_to_the_analyst(text: str) -> None:
    assert router.route(text) is Route.ANALYST


def test_messages_with_images_stay_with_the_analyst() -> None:
    assert router.route("reflect on what you learned", has_attachments=True) is Route.ANALYST


def test_long_analysis_requests_mentioning_lessons_stay_with_the_analyst() -> None:
    text = "Reflect on what you learned. " + "Then analyse the weekly chart in detail. " * 10
    assert len(text) > router.MAX_ROUTED_CHARS
    assert router.route(text) is Route.ANALYST


def test_none_goes_to_the_analyst() -> None:
    assert router.route(None) is Route.ANALYST


def test_answer_text_lists_proposals_after_the_summary() -> None:
    text = router.answer_text(
        "I read 4 lessons.",
        [
            {"id": "a", "kind": "memory", "title": "Uses 20/50 EMA"},
            {"id": "b", "kind": "best_practice", "title": "Weekly balance zones"},
            {"id": "c", "kind": "preference", "title": "Three touches"},
            {"id": "d", "kind": "skill_draft", "title": "Balance procedure"},
        ],
    )
    assert text.startswith("I read 4 lessons.\n\n**Proposals waiting for your approval**")
    assert "- Memory: Uses 20/50 EMA" in text
    assert "- Best practice: Weekly balance zones" in text
    assert "- Preference change: Three touches" in text
    assert "- Skill draft: Balance procedure" in text


def test_answer_text_without_anything() -> None:
    assert router.answer_text("", []) == "The reflection filed no proposals."
    assert router.answer_text("Nothing new.", []) == "Nothing new."


def test_why_not_an_agno_team_is_documented() -> None:
    doc = router.__doc__ or ""
    assert "Agno Team" in doc
    assert "model.response()" in doc


def test_analyst_is_told_where_reflection_lives() -> None:
    from app.agents import instructions

    text = " ".join(instructions.RULES)
    assert "/reflect" in text and "Reflect on recent learnings" in text
