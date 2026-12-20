"""Normalized annotations to openalgo-charts drawings, and drawings back to anchors.

Outbound (:func:`to_native`): one annotation becomes one drawing in the
library's plain-JSON model (``{id, tool, points, style, text?, props,
paneIndex, zIndex, visible, policy?}``; openalgo-charts src/draw/types.ts),
plus, for line tools that carry a label or the "AI" tag, one companion
``text`` drawing with the id ``<annotation_id>:label``. Line tools render
no text of their own (docs/phase0-research.md b1, Tool ids), which is why
the companion exists; it can be neither selected nor dragged, so a human
correction always lands on the line itself.

- The drawing id is the annotation id, so a drag reports an id the server
  knows.
- ``props.copilot`` carries ``{annotation_id, semantic, author, status,
  version, timeframe}``; props are persisted verbatim by the library.
- Colours are always explicit (semantics.resolve_style), never left to the
  library's theme fallback.
- Swing markers use the custom tool ``copilot-swing`` that the page
  registers before it loads drawings; ``props.swing`` is the canonical
  swing label (from the semantic, never the free-text label) and
  ``props.ai`` marks an agent proposal.
- This is the only mapping: the browser renders these drawings as they
  are and only narrows ``policy.editable`` (a drag is offered only on the
  annotation's own timeframe), so the workspace, the read-only chart mount
  and any future consumer show the same drawing for the same annotation.

Inbound (:func:`from_native`): only the anchors of a drawing are read.
Style, text, props, policy and visibility from the client are ignored (the
server owns the look), and a drawing that carries ``space`` or
``viewportPoints`` is refused outright: viewport anchors are screen
fractions with no price, and saving them would break replay.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from app.services.chart.errors import ChartValidationError
from app.services.chart.semantics import SWING_LABELS, ResolvedStyle, resolve_style

NATIVE_TOOLS: Final[dict[str, str]] = {
    "zone": "rectangle",
    "trendline": "trend-line",
    "ray": "ray",
    "hline": "horizontal-line",
    "vline": "vertical-line",
    "text": "text",
    "swing": "copilot-swing",
}
TOOLS_FROM_NATIVE: Final[dict[str, str]] = {native: tool for tool, native in NATIVE_TOOLS.items()}
# Line tools draw no label, so a label (or the AI tag) needs a companion.
COMPANION_TOOLS: Final[frozenset[str]] = frozenset({"trendline", "ray", "hline", "vline"})
LABEL_SUFFIX: Final = ":label"
VIEWPORT_KEYS: Final[frozenset[str]] = frozenset({"space", "viewportPoints"})
MAX_DISPLAY_TEXT: Final = 200
MAX_NOTE_TEXT: Final = 280
# Zones paint under the candles so the bars stay readable; labels on top.
Z_ZONE: Final = -1
Z_LINE: Final = 1
Z_LABEL: Final = 2
# Control characters never belong in chart text (the canvas would print
# boxes); newline is kept for multi-line notes.
_CONTROL: Final = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")


@dataclass(slots=True)
class NativeSet:
    """The drawings one annotation becomes: the main drawing and its companions."""

    drawing: dict[str, Any]
    companions: list[dict[str, Any]] = field(default_factory=list)

    def all(self) -> list[dict[str, Any]]:
        return [self.drawing, *self.companions]


def clean_text(value: Any, limit: int = MAX_DISPLAY_TEXT) -> str:
    """Text safe to paint: no control characters, trimmed, length-limited."""
    if not isinstance(value, str):
        return ""
    return _CONTROL.sub("", value).strip()[:limit]


def label_text(annotation: Mapping[str, Any], style: ResolvedStyle) -> str:
    """What the drawing's label shows: the label, prefixed by the AI tag on proposals."""
    label = clean_text(annotation.get("label"))
    if style.tag:
        return f"{style.tag}: {label}" if label else style.tag
    return label


def swing_label(annotation: Mapping[str, Any]) -> str:
    """The swing kind the marker draws: always the canonical semantic, never the label.

    The label is free text from the proposer ("Lower low after break");
    the semantic is what the server validated the price against (the bar
    high for HH/LH/SH, the low for HL/LL/SL), so it alone decides the side.
    """
    semantic = str(annotation.get("semantic") or "").upper()
    return semantic if semantic in SWING_LABELS else "SH"


def _copilot_props(annotation: Mapping[str, Any], role: str = "drawing") -> dict[str, Any]:
    return {
        "annotation_id": annotation["id"],
        "semantic": annotation["semantic"],
        "author": annotation["author"],
        "status": annotation["status"],
        "version": annotation["version"],
        "timeframe": annotation["timeframe"],
        "role": role,
    }


def _points(annotation: Mapping[str, Any]) -> list[dict[str, Any]]:
    # The library needs a number for every price; a vline is anchored on a
    # bar close by the service, so None only appears in hand-built input
    # (the browser then borrows the close of the bar under it).
    return [
        {"time": int(p["time"]), "price": float(p["price"]) if p.get("price") is not None else 0.0}
        for p in annotation["points"]
    ]


def _line_style(style: ResolvedStyle) -> dict[str, Any]:
    return {"color": style.stroke, "lineWidth": style.line_width, "lineStyle": style.line_style}


def _main_drawing(annotation: Mapping[str, Any], style: ResolvedStyle) -> dict[str, Any]:
    tool = annotation["tool"]
    status = annotation["status"]
    text = label_text(annotation, style)
    drawing: dict[str, Any] = {
        "id": annotation["id"],
        "tool": NATIVE_TOOLS[tool],
        "points": _points(annotation),
        "paneIndex": 0,
        "zIndex": Z_ZONE if tool == "zone" else Z_LINE,
        "props": {"copilot": _copilot_props(annotation)},
        # Always explicit: a patch merges the policy flag by flag, so leaving
        # a flag out would never lift an earlier ``editable: false``. A
        # rejected drawing shown for reference is read-only; it is restored
        # through the panel, not by dragging it back. The browser narrows
        # ``editable`` further (only on the annotation's own timeframe).
        "policy": {"editable": status != "rejected", "selectable": True},
    }
    if tool == "zone":
        drawing["style"] = {
            **_line_style(style),
            "fill": True,
            "fillColor": style.fill,
            "fillOpacity": style.fill_opacity,
        }
        if text:
            drawing["text"] = {
                "value": text,
                "color": style.text,
                "fontSize": 11,
                "bold": status != "proposed",
                "position": "inside",
                "align": "left",
                "valign": "top",
            }
    elif tool in ("trendline", "ray"):
        drawing["style"] = {
            **_line_style(style),
            "extendLeft": False,
            "extendRight": tool == "ray",
        }
    elif tool == "hline":
        drawing["style"] = {**_line_style(style), "showLabels": True}
    elif tool == "vline":
        drawing["style"] = _line_style(style)
    elif tool == "text":
        body = (
            clean_text(annotation.get("note"), MAX_NOTE_TEXT)
            or clean_text(annotation.get("label"))
            or "Note"
        )
        drawing["style"] = {"color": style.stroke}
        drawing["text"] = {
            "value": f"{style.tag}: {body}" if style.tag else body,
            "color": style.text,
            "fontSize": 12,
            "wrap": True,
            "wrapWidth": 240,
            "valign": "bottom",
            "background": True,
            "backgroundColor": style.surface,
            "backgroundOpacity": 0.85,
            "border": True,
            "borderColor": style.stroke,
        }
    elif tool == "swing":
        # The copilot-swing tool (static/js/workspace/swing-tool.js) reads
        # props.swing as the label string and props.ai for the AI tag; it
        # draws no text block, so none is sent.
        drawing["style"] = {
            "color": style.stroke,
            "lineWidth": style.line_width,
            "lineStyle": style.line_style,
        }
        drawing["props"]["swing"] = swing_label(annotation)
        drawing["props"]["ai"] = style.tag is not None
    return drawing


def _companion(annotation: Mapping[str, Any], style: ResolvedStyle, text: str) -> dict[str, Any]:
    tool = annotation["tool"]
    points = _points(annotation)
    # Lines are labelled at their right end, levels and verticals at the anchor.
    anchor = points[-1] if tool in ("trendline", "ray") else points[0]
    return {
        "id": f"{annotation['id']}{LABEL_SUFFIX}",
        "tool": "text",
        "points": [dict(anchor)],
        "style": {"color": style.stroke},
        "text": {
            "value": text,
            "color": style.text,
            "fontSize": 11,
            "valign": "bottom",
            "align": "left",
        },
        "paneIndex": 0,
        "zIndex": Z_LABEL,
        # Not selectable, not editable, not listed: a click goes through to
        # the line, so a correction always lands on the line itself.
        "policy": {"selectable": False, "editable": False, "listed": False},
        "props": {"copilot": _copilot_props(annotation, role="label")},
    }


def to_native(
    annotation: Mapping[str, Any], *, theme: str = "light", show_rejected: bool = False
) -> NativeSet:
    """The openalgo-charts drawings for one normalized annotation."""
    tool = annotation["tool"]
    if tool not in NATIVE_TOOLS:
        raise ChartValidationError(f"unknown tool {tool!r}")
    style = resolve_style(
        tool, annotation["semantic"], annotation["author"], annotation["status"], theme
    )
    drawing = _main_drawing(annotation, style)
    rejected = annotation["status"] == "rejected"
    visible = not rejected or show_rejected
    drawing["visible"] = visible
    companions: list[dict[str, Any]] = []
    text = label_text(annotation, style)
    if tool in COMPANION_TOOLS and text:
        companion = _companion(annotation, style, text)
        companion["visible"] = visible
        companions.append(companion)
    return NativeSet(drawing=drawing, companions=companions)


# Inbound.


def reject_viewport_keys(value: Any, *, depth: int = 0) -> None:
    """Refuse ``space`` and ``viewportPoints`` anywhere in a client payload."""
    if depth > 8:
        raise ChartValidationError("payload is nested too deeply")
    if isinstance(value, Mapping):
        found = VIEWPORT_KEYS.intersection(str(k) for k in value)
        if found:
            raise ChartValidationError(
                f"{', '.join(sorted(found))} is not accepted: corrections must be anchored "
                "in time and price, not on the screen"
            )
        for item in value.values():
            reject_viewport_keys(item, depth=depth + 1)
    elif isinstance(value, list):
        for item in value:
            reject_viewport_keys(item, depth=depth + 1)


def _native_point(item: Any, i: int) -> dict[str, Any]:
    if not isinstance(item, Mapping):
        raise ChartValidationError(f"point {i} must be an object with time and price")
    out: dict[str, Any] = {}
    for key in ("time", "price"):
        value = item.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ChartValidationError(f"point {i} {key} must be a number")
        try:
            finite = math.isfinite(float(value))
        except OverflowError:
            finite = False
        if not finite:
            raise ChartValidationError(f"point {i} {key} must be finite")
        out[key] = value
    return out


def from_native(drawing: Any) -> dict[str, Any]:
    """``{id, tool, points}`` read from a client drawing; everything else is ignored."""
    if not isinstance(drawing, Mapping):
        raise ChartValidationError("drawing must be an object")
    reject_viewport_keys(drawing)
    drawing_id = drawing.get("id")
    if not isinstance(drawing_id, str) or not drawing_id:
        raise ChartValidationError("drawing id is required")
    if drawing_id.endswith(LABEL_SUFFIX):
        raise ChartValidationError("a label companion cannot be edited; edit its drawing")
    native_tool = drawing.get("tool")
    tool = TOOLS_FROM_NATIVE.get(native_tool) if isinstance(native_tool, str) else None
    if tool is None:
        raise ChartValidationError(f"unsupported drawing tool {native_tool!r}")
    raw_points = drawing.get("points")
    if not isinstance(raw_points, list) or not raw_points:
        raise ChartValidationError("drawing points must be a non-empty list")
    props = drawing.get("props")
    copilot = props.get("copilot") if isinstance(props, Mapping) else None
    if isinstance(copilot, Mapping) and copilot.get("annotation_id") not in (None, drawing_id):
        raise ChartValidationError("drawing id does not match its annotation id")
    return {
        "id": drawing_id,
        "tool": tool,
        "points": [_native_point(item, i) for i, item in enumerate(raw_points)],
    }
