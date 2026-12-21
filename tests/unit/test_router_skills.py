"""Deterministic routing of skill-building requests to the Skill-builder agent.

A request needs the word "skill" with a building verb and, except for the
bare command, a learning source; trading phrases and questions about skills
stay with the Analyst, and reflection requests keep going to Reflection.
"""

from __future__ import annotations

import pytest

from app.agents import router, sse
from app.agents.router import Route


@pytest.mark.parametrize(
    "text",
    [
        "build skills from your recent learnings",
        "Build skills from my recent learnings.",
        "Build skills",
        "build skills now",
        "Please build new skills.",
        "create skills",
        "/build-skills",
        "/build_skills weekly",
        "turn my lessons into skills",
        "Turn what you learned into skills",
        "convert the skill drafts into skills",
        "Create skills from my best practices",
        "build skills from what you learned",
        "refine my skills based on the lessons",
        "update the skills from my corrections",
        "draft a skill from the lessons I taught you",
        "generate skills out of your memories",
    ],
)
def test_skill_requests_go_to_the_skill_builder(text: str) -> None:
    assert router.route(text) is Route.SKILL_BUILDER
    assert router.is_skill_builder_request(text)
    assert not router.is_reflection_request(text)


@pytest.mark.parametrize(
    "text",
    [
        "Build a position in RELIANCE",
        "build up a base on the weekly",
        "Is the stock building a base before the breakout?",
        "What skills do you have?",
        "Use the weekly balance skill on TCS",
        "Apply your balance zone skill to the daily chart",
        "Show me the skill you used",
        "Why did the skill draw that zone?",
        "Does the skill of reading charts matter?",
        "I want to build my skills as a trader",
        "Don't build skills yet, just analyse the chart",
        "no need to create skills from the lessons",
        "Mark the balance zone on the daily",
        "Build a trend line from the last two swing lows",
        "build me a top-down view of NIFTY",
    ],
)
def test_trading_and_skill_questions_stay_with_the_analyst(text: str) -> None:
    assert router.route(text) is Route.ANALYST


@pytest.mark.parametrize(
    "text",
    [
        "Reflect on what you learned",
        "propose rules from my lessons",
        "turn your learnings into rules",
        "build best practices from the corrections I made",
    ],
)
def test_reflection_requests_still_go_to_reflection(text: str) -> None:
    assert router.route(text) is Route.REFLECTION


def test_images_and_long_messages_stay_with_the_analyst() -> None:
    assert router.route("build skills", has_attachments=True) is Route.ANALYST
    long = "Build skills from my lessons. " + "Then analyse the weekly chart in detail. " * 10
    assert len(long) > router.MAX_ROUTED_CHARS
    assert router.route(long) is Route.ANALYST


def test_skill_answer_text_lists_drafts_with_pass_rates() -> None:
    text = router.skill_answer_text(
        "I read 4 lessons.",
        [
            {"skill_version_id": 7, "title": "Weekly balance", "version": 1, "kind": "new"},
            {"skill_version_id": 8, "title": "Swing levels", "version": 3, "kind": "edit"},
        ],
        [{"skill_version_id": 7, "pass_rate": 0.75}],
    )
    assert text.startswith("I read 4 lessons.\n\n**Skill drafts waiting for your review**")
    assert "- New skill: Weekly balance v1 (replay pass rate 75%)" in text
    assert "- Edit: Swing levels v3" in text
    assert router.skill_answer_text("", [], []) == "The skill builder drafted no skills."


def test_chat_events_include_skill_drafts_and_replays() -> None:
    assert {sse.SKILL_DRAFT, sse.SKILL_REPLAY} <= sse.EVENTS
    assert sse.format_event(sse.SKILL_DRAFT, {"skill_id": "s"}).startswith("event: draft\n")


# Review fix: requests to APPLY skills, and refusals, are not skill-building requests.


@pytest.mark.parametrize(
    "text",
    [
        "make the zones using skills from the best practice",
        "update the zones using skills from my lessons",
        "improve the analysis using skills from what you learned",
        "turn the lesson zone into a skill-based level",
        "redraw the levels with skills from my lessons",
        "I don't want you to build skills from my lessons",
        "Please do not, under any circumstances, create skills from my lessons",
        "never ever build skills from the lessons",
    ],
)
def test_skill_use_and_refusals_stay_with_the_analyst(text: str) -> None:
    assert router.route(text) is Route.ANALYST


@pytest.mark.parametrize(
    "text",
    [
        "build some new skills from my lessons",
        "please create a few new skills from the best practices",
        "don't forget to build skills from my lessons",
    ],
)
def test_determiners_and_encouragements_still_build(text: str) -> None:
    assert router.route(text) is Route.SKILL_BUILDER


# Acceptance fix D19: a request for a new version of a skill, or one addressed
# to the Skill builder by name, reaches the Skill builder.


@pytest.mark.parametrize(
    "text",
    [
        "Skill builder: draft a new version (v2) of the skill weekly-closing-balance-zones "
        "that changes only balance_min_touches from 3 to 2, keep everything else the same, "
        "and replay it against the lessons. This is a test of a looser variant; do not "
        "approve it.",
        "draft a new version of the skill weekly-zones with min touches 2",
        "create v3 of my skill weekly-zones",
        "Write a new version (v2) of the skill and replay it",
        "skill-builder, refine the weekly zones skill",
    ],
)
def test_new_skill_version_requests_go_to_the_skill_builder(text: str) -> None:
    assert router.route(text) is Route.SKILL_BUILDER


@pytest.mark.parametrize(
    "text",
    [
        "Which version of the skill did you use?",
        "Draw a new version of the zone with the skill's settings",
        "Don't draft a new version of the skill yet",
        "the skill builder made a draft yesterday, analyse TCS",
    ],
)
def test_version_questions_and_refusals_stay_with_the_analyst(text: str) -> None:
    assert router.route(text) is Route.ANALYST
