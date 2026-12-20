"""The settings panel framework and the text codecs of the analysis panel."""

from __future__ import annotations

import pytest

from app.agents.context import APPLIED_TOKEN_BUDGET, SKILLS_TOKEN_BUDGET
from app.agents.env import TurnLimits
from app.api.routes import settings_analysis as sa
from app.api.routes.settings_limits import AGENTS, PANELS, REPLAY
from app.api.routes.settings_panels import FieldParseError, choices, field_bounds, is_bool
from app.services.agent_limits import AgentLimits
from app.services.analysis.prefs import AnalysisPrefs
from app.services.skills import replay


def test_agent_limit_defaults_are_the_former_constants() -> None:
    limits = AgentLimits()
    assert limits.turn_limits() == TurnLimits()
    assert limits.knowledge_token_budget == APPLIED_TOKEN_BUDGET
    assert limits.skills_token_budget == SKILLS_TOKEN_BUDGET


def test_model_requests_must_exceed_tool_calls() -> None:
    with pytest.raises(ValueError, match="above max_tool_calls"):
        AgentLimits(max_tool_calls=40, max_model_requests=40)


def test_replay_form_bounds_follow_the_service() -> None:
    assert field_bounds(REPLAY.model, "price_atr") == f"more than 0, at most {replay.MAX_PRICE_ATR}"
    assert field_bounds(REPLAY.model, "time_bars") == f"at least 0, at most {replay.MAX_TIME_BARS}"


def test_field_introspection() -> None:
    assert choices(AnalysisPrefs, "swing_method") == ("pivot", "zigzag")
    assert choices(AnalysisPrefs, "pivot_left") == ()
    assert is_bool(AnalysisPrefs, "balance_merge")
    assert field_bounds(AnalysisPrefs, "balance_min_touches") == "at least 1, at most 50"
    assert field_bounds(AGENTS.model, "max_tool_calls") == "at least 1, at most 100"


def test_every_panel_field_exists_and_every_section_is_complete() -> None:
    for panel in PANELS:
        names = [name for name, _l, _h in panel.fields]
        assert len(names) == len(set(names)), panel.key
        for name in names:
            assert name in panel.model.model_fields, (panel.key, name)
        if panel.sections:
            listed = [n for _t, group in panel.sections for n in group]
            assert sorted(listed) == sorted(names), panel.key


def test_analysis_panel_covers_every_preference() -> None:
    names = {name for name, _l, _h in sa.ANALYSIS.fields}
    assert names == set(AnalysisPrefs.model_fields)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", None),
        ("  ", None),
        ("M, W, D, 1h", ["M", "W", "D", "1h"]),
        ("W/D 1h", ["W", "D", "1h"]),
    ],
)
def test_parse_stack(text: str, expected: list[str] | None) -> None:
    assert sa.parse_stack(text) == expected


def test_parse_stack_limits_the_count() -> None:
    with pytest.raises(FieldParseError):
        sa.parse_stack(", ".join(["D"] * 9))


def test_indicators_round_trip() -> None:
    default = AnalysisPrefs().model_dump()["preferred_indicators"]
    text = sa.indicators_to_text(default)
    assert text == "ema(period=20), ema(period=50), rsi(period=14)"
    assert sa.parse_indicators(text) == default


def test_parse_indicators_values() -> None:
    parsed = sa.parse_indicators(
        "supertrend(period=10, multiplier=3.5, show=true), vwap, ema(source=hl2)"
    )
    assert parsed == [
        {"name": "supertrend", "params": {"period": 10, "multiplier": 3.5, "show": True}},
        {"name": "vwap", "params": {}},
        {"name": "ema", "params": {"source": "hl2"}},
    ]
    assert sa.parse_indicators("") == []


@pytest.mark.parametrize(
    "text",
    [
        "ema(period=20",
        "ema period=20)",
        "ema((period=20))",
        "ema(period 20)",
        "ema(period=<script>)",
        "1ema(period=2)",
        "ema(period=inf)",
        ", ".join(["ema"] * 11),
    ],
)
def test_parse_indicators_refuses(text: str) -> None:
    with pytest.raises(FieldParseError):
        sa.parse_indicators(text)
