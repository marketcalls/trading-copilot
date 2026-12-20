"""The semantic catalogue: meanings per tool, style roles, palette and status styles."""

from __future__ import annotations

import re

import pytest

from app.services.chart import semantics
from app.services.chart.errors import ChartValidationError
from app.services.chart.geometry import POINT_COUNTS
from app.services.chart.semantics import (
    PALETTE,
    ROLES,
    SEMANTIC_ROLES,
    STATUS_STYLES,
    TOOL_SEMANTICS,
    canonical_semantic,
    catalogue,
    resolve_style,
    role_for,
    theme_or_default,
    with_alpha,
)

# openalgo-charts src/draw/migrate.ts COLOR: a colour the library keeps on load.
LIBRARY_COLOR = re.compile(
    r"^\s*(?:#[\da-f]{3,8}|[a-z]+|(?:rgba?|hsla?|hwb|(?:ok)?l(?:ab|ch)|color(?:-mix)?)"
    r"\([\w\s.,%/+-]*\))\s*$",
    re.I,
)
HEX = re.compile(r"^#[0-9a-f]{6}$")


def test_every_tool_of_the_contract_has_semantics_and_a_point_count() -> None:
    assert set(TOOL_SEMANTICS) == {"zone", "trendline", "ray", "hline", "vline", "text", "swing"}
    assert set(TOOL_SEMANTICS) == set(POINT_COUNTS)
    assert set(TOOL_SEMANTICS["zone"]) >= {"consolidation", "balance", "supply", "demand"}
    assert TOOL_SEMANTICS["swing"] == ("HH", "HL", "LH", "LL", "SH", "SL")


def test_every_semantic_has_a_known_role() -> None:
    for values in TOOL_SEMANTICS.values():
        for semantic in values:
            assert SEMANTIC_ROLES[semantic] in ROLES, semantic


def test_roles_match_market_meaning() -> None:
    assert role_for("demand") == role_for("support") == role_for("HL") == "bullish"
    assert role_for("supply") == role_for("resistance") == role_for("LH") == "bearish"
    assert role_for("balance") == "neutral"
    assert role_for("unknown-thing") == "neutral"


@pytest.mark.parametrize(
    ("tool", "given", "expected"),
    [
        ("zone", "Demand", "demand"),
        ("zone", "  balance ", "balance"),
        ("swing", "hh", "HH"),
        ("swing", "Sl", "SL"),
        ("hline", "RESISTANCE", "resistance"),
    ],
)
def test_canonical_semantic(tool: str, given: str, expected: str) -> None:
    assert canonical_semantic(tool, given) == expected


@pytest.mark.parametrize(
    ("tool", "given"),
    [("zone", "resistance"), ("swing", "HHH"), ("hline", ""), ("hline", None), ("hline", 5)],
)
def test_invalid_semantic_is_rejected_with_the_allowed_list(tool: str, given: object) -> None:
    with pytest.raises(ChartValidationError) as info:
        canonical_semantic(tool, given)
    assert TOOL_SEMANTICS[tool][0] in str(info.value)


def test_unknown_tool() -> None:
    with pytest.raises(ChartValidationError):
        canonical_semantic("fib", "level")


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_palette_is_complete_and_explicit(theme: str) -> None:
    for role in (*ROLES, "muted", "surface"):
        colours = PALETTE[theme][role]
        for key in ("stroke", "fill", "text"):
            assert HEX.match(colours[key]), (theme, role, key)


def test_dark_and_light_palettes_differ() -> None:
    assert PALETTE["light"]["bullish"]["stroke"] != PALETTE["dark"]["bullish"]["stroke"]


def test_with_alpha_produces_a_colour_the_library_keeps() -> None:
    assert with_alpha("#15803d", 1.0) == "#15803d"
    value = with_alpha("#15803d", 0.75)
    assert value == "rgba(21, 128, 61, 0.75)"
    assert LIBRARY_COLOR.match(value)


def test_proposed_agent_drawing_is_dashed_translucent_and_tagged() -> None:
    style = resolve_style("hline", "support", "agent", "proposed", "light")
    assert style.line_style == "dashed"
    assert style.stroke.startswith("rgba(")
    assert style.tag == "AI"
    assert style.role == "bullish"


@pytest.mark.parametrize("status", ["accepted", "edited"])
def test_accepted_and_edited_are_solid_and_untagged(status: str) -> None:
    style = resolve_style("hline", "support", "agent", status, "dark")
    assert style.line_style == "solid"
    assert style.tag is None
    assert style.stroke == PALETTE["dark"]["bullish"]["stroke"]


def test_rejected_is_dotted_and_muted() -> None:
    style = resolve_style("zone", "demand", "agent", "rejected", "light")
    assert style.line_style == "dotted"
    assert style.fill == PALETTE["light"]["muted"]["fill"]
    assert style.role == "bullish"  # the meaning is kept, only the look is muted


def test_human_proposals_get_no_ai_tag() -> None:
    assert resolve_style("hline", "support", "human", "proposed").tag is None


def test_status_styles_cover_every_status() -> None:
    assert set(STATUS_STYLES) == {"proposed", "accepted", "rejected", "edited"}


@pytest.mark.parametrize(
    ("value", "fallback", "expected"),
    [
        ("dark", "light", "dark"),
        (None, "dark", "dark"),
        (None, "system", "light"),
        ("x", "x", "light"),
    ],
)
def test_theme_or_default(value: object, fallback: str, expected: str) -> None:
    assert theme_or_default(value, fallback) == expected


def test_catalogue_is_json_ready() -> None:
    import json

    data = catalogue()
    assert json.loads(json.dumps(data))["tools"]["swing"] == list(semantics.SWING_LABELS)
    assert data["ai_tag"] == "AI"
