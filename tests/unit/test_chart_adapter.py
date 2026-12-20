"""Normalized annotations to openalgo-charts drawings and back, and hostile client input."""

from __future__ import annotations

import copy
import re
from typing import Any

import pytest

from app.services.chart.adapter import (
    LABEL_SUFFIX,
    NATIVE_TOOLS,
    clean_text,
    from_native,
    reject_viewport_keys,
    to_native,
)
from app.services.chart.errors import ChartValidationError
from app.services.chart.geometry import POINT_COUNTS

LIBRARY_COLOR = re.compile(
    r"^\s*(?:#[\da-f]{3,8}|[a-z]+|(?:rgba?|hsla?|hwb|(?:ok)?l(?:ab|ch)|color(?:-mix)?)"
    r"\([\w\s.,%/+-]*\))\s*$",
    re.I,
)
SEMANTIC = {
    "zone": "demand",
    "trendline": "trend_up",
    "ray": "trend_down",
    "hline": "support",
    "vline": "event",
    "text": "note",
    "swing": "HL",
}
STATUSES = ("proposed", "accepted", "edited", "rejected")


def _annotation(tool: str, status: str = "proposed", **extra: Any) -> dict[str, Any]:
    points = [
        {"time": 1_766_000_000 + i * 86_400, "price": 100.0 + i * 5, "price_source": "tool"}
        for i in range(POINT_COUNTS[tool])
    ]
    base = {
        "id": "7d0f4f4e-3c55-4c39-8f8d-2f5d4f8a1b11",
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "timeframe": "D",
        "tool": tool,
        "semantic": SEMANTIC[tool],
        "author": "agent",
        "status": status,
        "points": points,
        "label": "Level",
        "note": None,
        "version": 3,
    }
    return {**base, **extra}


def _colours(drawing: dict[str, Any]) -> list[str]:
    found = [drawing["style"].get(k) for k in ("color", "fillColor")]
    text = drawing.get("text") or {}
    found += [text.get(k) for k in ("color", "backgroundColor", "borderColor")]
    return [c for c in found if c is not None]


@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("tool", list(NATIVE_TOOLS))
def test_round_trip_for_every_tool_and_status(tool: str, status: str) -> None:
    annotation = _annotation(tool, status)
    native = to_native(annotation, theme="dark", show_rejected=True)
    drawing = native.drawing
    assert drawing["id"] == annotation["id"]
    assert drawing["tool"] == NATIVE_TOOLS[tool]
    assert drawing["paneIndex"] == 0
    assert drawing["props"]["copilot"] == {
        "annotation_id": annotation["id"],
        "semantic": SEMANTIC[tool],
        "author": "agent",
        "status": status,
        "version": 3,
        "timeframe": "D",
        "role": "drawing",
    }
    # Every colour is explicit and survives the library's colour check.
    colours = _colours(drawing)
    assert colours and all(LIBRARY_COLOR.match(c) for c in colours)
    assert "space" not in drawing and "viewportPoints" not in drawing

    back = from_native(copy.deepcopy(drawing))
    assert back["id"] == annotation["id"]
    assert back["tool"] == tool
    assert back["points"] == [
        {"time": p["time"], "price": p["price"]} for p in annotation["points"]
    ]


@pytest.mark.parametrize("tool", ["trendline", "ray", "hline", "vline"])
def test_line_tools_with_a_label_get_a_locked_companion(tool: str) -> None:
    native = to_native(_annotation(tool, "accepted", label="Prior high"))
    (companion,) = native.companions
    assert companion["id"] == native.drawing["id"] + LABEL_SUFFIX
    assert companion["tool"] == "text"
    assert companion["text"]["value"] == "Prior high"
    assert companion["policy"] == {"selectable": False, "editable": False, "listed": False}
    assert companion["props"]["copilot"]["role"] == "label"
    expected_anchor = native.drawing["points"][-1 if tool in ("trendline", "ray") else 0]
    assert companion["points"] == [expected_anchor]


def test_proposal_without_label_still_shows_the_ai_tag() -> None:
    native = to_native(_annotation("hline", "proposed", label=None))
    assert [c["text"]["value"] for c in native.companions] == ["AI"]
    tagged = to_native(_annotation("hline", "proposed", label="Swing high"))
    assert tagged.companions[0]["text"]["value"] == "AI: Swing high"


def test_accepted_line_without_label_has_no_companion() -> None:
    assert to_native(_annotation("hline", "accepted", label=None)).companions == []


@pytest.mark.parametrize("tool", ["zone", "text"])
def test_text_bearing_tools_carry_their_own_label(tool: str) -> None:
    native = to_native(_annotation(tool, "proposed", label="Demand"))
    assert native.companions == []
    assert native.drawing["text"]["value"].startswith("AI")


def test_swing_proposal_carries_the_ai_flag_and_no_text_block() -> None:
    # The copilot-swing tool paints its own "AI HL" text from props.
    native = to_native(_annotation("swing", "proposed", semantic="HL", label="Demand"))
    assert native.companions == []
    assert native.drawing["props"]["ai"] is True
    assert "text" not in native.drawing
    accepted = to_native(_annotation("swing", "accepted", semantic="HL"))
    assert accepted.drawing["props"]["ai"] is False


def test_proposed_is_dashed_accepted_solid() -> None:
    proposed = to_native(_annotation("trendline", "proposed")).drawing["style"]
    accepted = to_native(_annotation("trendline", "accepted")).drawing["style"]
    assert proposed["lineStyle"] == "dashed" and proposed["color"].startswith("rgba(")
    assert accepted["lineStyle"] == "solid" and accepted["color"].startswith("#")


def test_ray_extends_right_and_trend_line_does_not() -> None:
    assert to_native(_annotation("ray")).drawing["style"]["extendRight"] is True
    assert to_native(_annotation("trendline")).drawing["style"]["extendRight"] is False


def test_zone_paints_under_the_candles_with_a_fill() -> None:
    drawing = to_native(_annotation("zone")).drawing
    assert drawing["zIndex"] < 0
    assert drawing["style"]["fill"] is True and drawing["style"]["fillOpacity"] > 0


def test_swing_marker_kind_follows_the_semantic_not_the_label() -> None:
    # props.swing is the string the registered copilot-swing tool reads.
    high = to_native(_annotation("swing", semantic="LH", label="LH")).drawing
    low = to_native(_annotation("swing", semantic="LL", label="Lower low after break")).drawing
    assert high["props"]["swing"] == "LH"
    assert low["props"]["swing"] == "LL"
    assert high["tool"] == "copilot-swing"


def test_rejected_is_hidden_unless_asked_and_never_draggable() -> None:
    hidden = to_native(_annotation("hline", "rejected"))
    assert hidden.drawing["visible"] is False
    assert all(c["visible"] is False for c in hidden.companions)
    shown = to_native(_annotation("hline", "rejected"), show_rejected=True)
    assert shown.drawing["visible"] is True
    assert shown.drawing["policy"] == {"editable": False, "selectable": True}
    # Always explicit: a patch merges policy flags, so an omitted flag would
    # never lift an earlier editable: false.
    accepted = to_native(_annotation("hline", "accepted")).drawing
    assert accepted["policy"] == {"editable": True, "selectable": True}


def test_theme_changes_colours() -> None:
    light = to_native(_annotation("hline", "accepted"), theme="light").drawing["style"]["color"]
    dark = to_native(_annotation("hline", "accepted"), theme="dark").drawing["style"]["color"]
    assert light != dark


def test_control_characters_never_reach_chart_text() -> None:
    native = to_native(_annotation("zone", "accepted", label="Supply\x00\x1b[31m zone\x7f"))
    assert native.drawing["text"]["value"] == "Supply[31m zone"
    assert clean_text("a\nb\tc") == "a\nbc"
    assert clean_text(None) == ""
    assert len(clean_text("x" * 500)) == 200


# Hostile client patches.


def _dragged() -> dict[str, Any]:
    return copy.deepcopy(to_native(_annotation("trendline", "accepted")).drawing)


def test_viewport_space_is_refused() -> None:
    drawing = _dragged()
    drawing["space"] = "viewport"
    with pytest.raises(ChartValidationError, match="space"):
        from_native(drawing)


def test_viewport_points_are_refused() -> None:
    drawing = _dragged()
    drawing["viewportPoints"] = [{"x": 0.1, "y": 0.2}, {"x": 0.5, "y": 0.5}]
    with pytest.raises(ChartValidationError, match="viewportPoints"):
        from_native(drawing)


def test_nested_viewport_keys_are_refused_anywhere() -> None:
    with pytest.raises(ChartValidationError):
        reject_viewport_keys({"points": [{"time": 1, "price": 2, "space": "viewport"}]})
    with pytest.raises(ChartValidationError):
        reject_viewport_keys([{"a": {"b": [{"viewportPoints": []}]}}])
    reject_viewport_keys({"points": [{"time": 1, "price": 2}]})  # clean input passes


def test_client_style_text_and_props_are_ignored() -> None:
    drawing = _dragged()
    drawing["style"] = {"color": "url(javascript:alert(1))", "lineWidth": 50}
    drawing["text"] = {"value": "<img src=x onerror=alert(1)>"}
    drawing["policy"] = {"editable": False}
    drawing["props"]["copilot"]["status"] = "accepted"
    drawing["props"]["evil"] = {"__proto__": {"polluted": True}}
    assert set(from_native(drawing)) == {"id", "tool", "points"}


def test_label_companions_cannot_be_edited() -> None:
    companion = to_native(_annotation("hline", "accepted")).companions[0]
    with pytest.raises(ChartValidationError, match="companion"):
        from_native(companion)


def test_annotation_id_mismatch_is_refused() -> None:
    drawing = _dragged()
    drawing["props"]["copilot"]["annotation_id"] = "someone-else"
    with pytest.raises(ChartValidationError):
        from_native(drawing)


@pytest.mark.parametrize(
    "points",
    [
        [{"time": "1766000000", "price": 100.0}],
        [{"time": 1766000000, "price": True}],
        [{"time": 1766000000, "price": float("inf")}],
        [{"time": 1766000000}],
        ["1766000000,100"],
        [],
        None,
    ],
)
def test_malformed_native_points_are_refused(points: Any) -> None:
    drawing = _dragged()
    drawing["points"] = points
    with pytest.raises(ChartValidationError):
        from_native(drawing)


@pytest.mark.parametrize("drawing", [None, [], "drawing", {"tool": "trend-line"}])
def test_non_drawings_are_refused(drawing: Any) -> None:
    with pytest.raises(ChartValidationError):
        from_native(drawing)


def test_unknown_native_tool_is_refused() -> None:
    drawing = _dragged()
    drawing["tool"] = "fib-retracement"
    with pytest.raises(ChartValidationError):
        from_native(drawing)
