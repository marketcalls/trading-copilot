"""Instruction fixes from the acceptance run (model behaviour D10 and D11, D5 token cost).

The model's behaviour cannot be unit tested, but what it is told can: these
tests pin the rules that keep Applied honest, map format and close-based
rules to preference changes, and stop Reflection from excusing a lesson with
"the settings already match".
"""

from __future__ import annotations

from app.agents import instructions, reflection


def _joined(parts: list[str]) -> str:
    return "\n".join(parts)


def test_answer_style_adds_its_line_only_when_not_the_default() -> None:
    default = _joined(instructions.build_instructions())
    assert "Answer style (the user's setting)" not in default
    concise = _joined(instructions.build_instructions(answer_style="concise"))
    assert "Answer style (the user's setting): concise" in concise
    detailed = _joined(instructions.build_instructions(answer_style="detailed"))
    assert "Answer style (the user's setting): detailed" in detailed
    assert instructions.answer_style_text("structured_brief") is None
    assert instructions.answer_style_text(None) is None


def test_the_persona_and_teach_sections_still_come_after_the_style() -> None:
    parts = instructions.build_instructions(
        teach_mode=True, persona=("PERSONA", "SAFETY"), answer_style="concise"
    )
    assert parts[-2:] == ["PERSONA", "SAFETY"]
    assert parts.index(instructions.TEACH_MODE) > parts.index(
        instructions.ANSWER_STYLES_TEXT["concise"]
    )


def test_applied_lists_only_what_the_answer_followed() -> None:
    text = _joined(instructions.build_instructions())
    assert "List an item under Applied only when this answer actually does what it says" in text
    assert "If you did not follow an item, leave it out of Applied." in text


def test_close_based_zone_rules_go_through_the_detector_overrides() -> None:
    text = _joined(instructions.build_instructions())
    assert "balance_edge_source='close'" in text and "balance_touch_source='close'" in text
    assert "not by rebuilding zones from get_ohlcv" in text


def test_reflection_accounts_for_every_preference_lesson() -> None:
    text = _joined(reflection.build_instructions())
    assert "Account for every lesson that states a preference or a rule" in text
    assert "Default settings do not count as stored" in text
    assert "answer_style='concise'" in text
    assert "balance_min_touches_by_tf" in text


def test_no_em_or_en_dashes_in_agent_instructions() -> None:
    for parts in (
        instructions.build_instructions(teach_mode=True, answer_style="concise"),
        instructions.build_instructions(answer_style="detailed"),
        reflection.build_instructions(),
    ):
        text = _joined(parts)
        assert "\u2014" not in text and "\u2013" not in text


def test_a_followed_skill_sets_its_parameters_without_restated_overrides() -> None:
    """Acceptance fix D14: the instructions no longer ask the Analyst to mask a skill."""
    text = " ".join(_joined(instructions.build_instructions()).split())
    assert "or a skill you follow in this answer sets them" in text
    assert "do not restate them as overrides" in text
    assert "take precedence over overrides you pass for the same keys" in text
    assert "do not follow a skill when the user asks in this message for settings" in text


def test_zone_edges_are_checked_against_the_closes_before_drawing() -> None:
    """Acceptance finding M1: a zone that hides a close beyond its edge is not drawn as is."""
    text = " ".join(_joined(instructions.build_instructions()).split())
    assert "If a close lies beyond an edge, the edge is not where the rule puts it" in text


# Re-check M2: a followed skill that finds no zones is reported, not bypassed.


def test_a_followed_skill_with_no_zones_is_reported_not_worked_around() -> None:
    text = " ".join(instructions.build_instructions())
    assert "report that the skill finds none there with its parameters" in text
    assert "do not call the tool again with overrides" in text
    assert "balance_min_touches_by_tf" in text
    assert "do not cite the skill as followed" in text


# Re-check token cost: the edge check reads the detector result, not get_ohlcv.


def test_the_edge_check_uses_the_detector_result_not_new_bars() -> None:
    text = " ".join(instructions.build_instructions())
    assert "closes.highest" in text and "closes.above_high" in text
    assert "do not call get_ohlcv again for this check" in text
    assert "check its edges against the closes you hold" not in text


def test_teach_mode_asks_a_clarifying_question() -> None:
    assert "End each reply with one short clarifying question" in instructions.TEACH_MODE
