"""The semantic catalogue: what each drawing tool may mean, and how it looks.

A proposer never picks a colour. It says what a drawing means (a demand
zone, a resistance level, a higher low) and the catalogue maps that meaning
to a style role (bullish, bearish, neutral, ...), and the role to explicit
colours for the light and the dark theme. Explicit colours matter because
openalgo-charts paints an unset colour in the theme's line colour, which
would make every agent drawing look alike (docs/phase0-research.md b1,
Styling).

Review status changes the stroke, not the meaning: an agent proposal is
dashed and translucent with a small "AI" tag until a human accepts it;
accepted and edited drawings are solid; rejected ones are dotted and muted
(and hidden unless the client asks for them).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Final, Literal

from app.services.chart.errors import ChartValidationError

Theme = Literal["light", "dark"]
THEMES: Final[tuple[str, ...]] = ("light", "dark")

# Swing labels: higher high, higher low, lower high, lower low, and plain
# swing high / swing low when there is no earlier swing to compare with.
SWING_LABELS: Final[tuple[str, ...]] = ("HH", "HL", "LH", "LL", "SH", "SL")
SWING_HIGH_LABELS: Final[frozenset[str]] = frozenset({"HH", "LH", "SH"})

_LINE_SEMANTICS: Final[tuple[str, ...]] = ("trend_up", "trend_down", "trend", "channel")

TOOL_SEMANTICS: Final[dict[str, tuple[str, ...]]] = {
    "zone": ("consolidation", "balance", "supply", "demand"),
    "trendline": _LINE_SEMANTICS,
    "ray": _LINE_SEMANTICS,
    "hline": (
        "support",
        "resistance",
        "swing_high",
        "swing_low",
        "level",
        "target",
        "invalidation",
    ),
    "vline": ("event", "session", "breakout", "marker"),
    "text": ("note", "observation", "warning"),
    "swing": SWING_LABELS,
}

ROLES: Final[tuple[str, ...]] = ("bullish", "bearish", "neutral", "info", "warning", "note")

SEMANTIC_ROLES: Final[dict[str, str]] = {
    "demand": "bullish",
    "support": "bullish",
    "trend_up": "bullish",
    "swing_low": "bullish",
    "HH": "bullish",
    "HL": "bullish",
    "supply": "bearish",
    "resistance": "bearish",
    "trend_down": "bearish",
    "swing_high": "bearish",
    "LH": "bearish",
    "LL": "bearish",
    "consolidation": "neutral",
    "balance": "neutral",
    "trend": "neutral",
    "channel": "neutral",
    "level": "neutral",
    "SH": "neutral",
    "SL": "neutral",
    "event": "info",
    "session": "info",
    "breakout": "info",
    "marker": "info",
    "target": "info",
    "invalidation": "warning",
    "warning": "warning",
    "note": "note",
    "observation": "note",
}

# Explicit colours per theme and role: stroke, fill and label text. The dark
# palette is lighter so lines keep their contrast on a dark background.
PALETTE: Final[dict[str, dict[str, dict[str, str]]]] = {
    "light": {
        "bullish": {"stroke": "#15803d", "fill": "#22c55e", "text": "#14532d"},
        "bearish": {"stroke": "#b91c1c", "fill": "#ef4444", "text": "#7f1d1d"},
        "neutral": {"stroke": "#1d4ed8", "fill": "#3b82f6", "text": "#1e3a8a"},
        "info": {"stroke": "#6d28d9", "fill": "#8b5cf6", "text": "#4c1d95"},
        "warning": {"stroke": "#b45309", "fill": "#f59e0b", "text": "#78350f"},
        "note": {"stroke": "#334155", "fill": "#94a3b8", "text": "#0f172a"},
        "muted": {"stroke": "#94a3b8", "fill": "#cbd5e1", "text": "#64748b"},
        "surface": {"stroke": "#e2e8f0", "fill": "#ffffff", "text": "#0f172a"},
    },
    "dark": {
        "bullish": {"stroke": "#4ade80", "fill": "#22c55e", "text": "#bbf7d0"},
        "bearish": {"stroke": "#f87171", "fill": "#ef4444", "text": "#fecaca"},
        "neutral": {"stroke": "#60a5fa", "fill": "#3b82f6", "text": "#bfdbfe"},
        "info": {"stroke": "#a78bfa", "fill": "#8b5cf6", "text": "#ddd6fe"},
        "warning": {"stroke": "#fbbf24", "fill": "#f59e0b", "text": "#fde68a"},
        "note": {"stroke": "#cbd5e1", "fill": "#64748b", "text": "#f1f5f9"},
        "muted": {"stroke": "#64748b", "fill": "#334155", "text": "#94a3b8"},
        "surface": {"stroke": "#334155", "fill": "#0f172a", "text": "#f1f5f9"},
    },
}


@dataclass(frozen=True, slots=True)
class StatusStyle:
    line_style: str  # openalgo-charts DrawingStyle.lineStyle
    line_width: float
    stroke_alpha: float  # applied to the stroke colour (translucent proposals)
    fill_opacity: float
    muted: bool = False


STATUS_STYLES: Final[dict[str, StatusStyle]] = {
    "proposed": StatusStyle("dashed", 1.5, 0.75, 0.08),
    "accepted": StatusStyle("solid", 2.0, 1.0, 0.14),
    "edited": StatusStyle("solid", 2.0, 1.0, 0.14),
    "rejected": StatusStyle("dotted", 1.0, 0.6, 0.05, muted=True),
}

AI_TAG: Final = "AI"


@dataclass(frozen=True, slots=True)
class ResolvedStyle:
    """Everything the adapter needs to paint one annotation."""

    role: str
    stroke: str
    fill: str
    text: str
    surface: str
    line_style: str
    line_width: float
    fill_opacity: float
    tag: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def semantics_for(tool: str) -> tuple[str, ...]:
    try:
        return TOOL_SEMANTICS[tool]
    except KeyError:
        raise ChartValidationError(
            f"unknown tool {tool!r}; one of {', '.join(TOOL_SEMANTICS)}"
        ) from None


def canonical_semantic(tool: str, semantic: Any) -> str:
    """The catalogue spelling of ``semantic`` for ``tool`` (swing labels are upper case)."""
    allowed = semantics_for(tool)
    if not isinstance(semantic, str) or not semantic.strip():
        raise ChartValidationError(f"semantic is required; for {tool}: {', '.join(allowed)}")
    text = semantic.strip()
    text = text.upper() if tool == "swing" else text.lower()
    if text not in allowed:
        raise ChartValidationError(
            f"semantic {semantic!r} is not valid for {tool}; one of {', '.join(allowed)}"
        )
    return text


def role_for(semantic: str) -> str:
    return SEMANTIC_ROLES.get(semantic, "neutral")


def theme_or_default(value: Any, fallback: str = "light") -> Theme:
    """A chart theme from a request value or the saved preference ("system" -> light)."""
    if value in THEMES:
        return value  # type: ignore[no-any-return]
    return "dark" if fallback == "dark" else "light"


def with_alpha(color: str, alpha: float) -> str:
    """``#rrggbb`` as ``rgba(r, g, b, a)``; full opacity keeps the hex string.

    The result passes openalgo-charts' colour check (one colour function over
    numbers), so the library keeps it instead of dropping it on load.
    """
    if alpha >= 1.0:
        return color
    value = color.lstrip("#")
    red, green, blue = (int(value[i : i + 2], 16) for i in (0, 2, 4))
    return f"rgba({red}, {green}, {blue}, {round(alpha, 3)})"


def resolve_style(
    tool: str, semantic: str, author: str, status: str, theme: str = "light"
) -> ResolvedStyle:
    """Colours and stroke for one annotation in one theme."""
    palette = PALETTE[theme_or_default(theme)]
    status_style = STATUS_STYLES.get(status, STATUS_STYLES["proposed"])
    role = "muted" if status_style.muted else role_for(semantic)
    colours = palette[role]
    # Swing markers and notes are text; a thinner line keeps them light.
    width = 1.0 if tool in ("text", "swing") else status_style.line_width
    return ResolvedStyle(
        role=role_for(semantic),
        stroke=with_alpha(colours["stroke"], status_style.stroke_alpha),
        fill=colours["fill"],
        text=colours["text"],
        surface=palette["surface"]["fill"],
        line_style=status_style.line_style,
        line_width=width,
        fill_opacity=status_style.fill_opacity,
        tag=AI_TAG if author == "agent" and status == "proposed" else None,
    )


def catalogue() -> dict[str, Any]:
    """The whole catalogue as JSON, for the agent and the browser."""
    return {
        "tools": {tool: list(values) for tool, values in TOOL_SEMANTICS.items()},
        "roles": {semantic: role for semantic, role in SEMANTIC_ROLES.items()},
        "palette": PALETTE,
        "status_styles": {status: asdict(style) for status, style in STATUS_STYLES.items()},
        "swing_labels": list(SWING_LABELS),
        "ai_tag": AI_TAG,
    }
