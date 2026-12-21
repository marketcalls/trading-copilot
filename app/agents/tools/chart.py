"""Chart tools: read the state, propose drawings, clear own proposals, the snapshot.

The agent draws only through :func:`draw_annotations`, which calls
``AnnotationService.propose`` with author ``agent`` (status ``proposed``)
and a ``source`` naming the model, the run and the tool results the drawing
rests on. Hybrid price rules apply there: every anchor time must be a real
bar, prices are snapped to the tick and checked against the bar range. A
rejected item comes back with hints (nearest bar times, allowed prices) so
the model can correct it within the same turn; the number of draw calls per
turn is bounded so a confused model cannot loop.

Image estimates keep their label whatever the model sends: a point whose
time and price equal a ``map_image_to_chart`` candidate of this turn is
stored with ``price_source: 'estimated_image'`` unless a data result of
this turn contains that exact price. Only ``confirm_annotation_prices``
(app/agents/tools/corrections.py) turns an estimate into ``snapped``.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agents.env import ToolEnv, ToolError, ToolOutput
from app.agents.tools.common import target

Tool = Literal["zone", "trendline", "ray", "hline", "vline", "text", "swing"]


class AnchorPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    time: int = Field(description="UTC epoch seconds of a real bar of the timeframe.")
    price: float | None = Field(
        default=None, description="Price from a tool result; omit only for vline."
    )
    # Phase 6: a price read from an attached image keeps this source (shown
    # as "estimated from image") until the user accepts the drawing or
    # confirm_annotation_prices confirms it against the bars ("snapped").
    price_source: Literal["tool", "estimated_image"] | None = Field(
        default=None,
        description="estimated_image for a price taken from a map_image_to_chart candidate "
        "that no data tool confirmed; omit otherwise.",
    )


class AnnotationItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: Tool = Field(
        description=(
            "zone (2 points: opposite corners), trendline or ray (2 points), hline, vline, "
            "text or swing (1 point)."
        )
    )
    semantic: str | None = Field(
        default=None,
        description=(
            "Meaning: zone: consolidation, balance, supply, demand; trendline/ray: "
            "trend_up, trend_down, trend, channel; hline: support, resistance, swing_high, "
            "swing_low, level, target, invalidation; vline: event, session, breakout, "
            "marker; text: note, observation, warning; swing: HH, HL, LH, LL, SH, SL."
        ),
    )
    points: list[AnchorPoint] = Field(description="Anchor points (count depends on the tool).")
    label: str | None = Field(default=None, description="Short label shown on the chart.")
    note: str | None = Field(default=None, description="Why this drawing (one or two lines).")
    visible_on: list[str] | None = Field(
        default=None, description="Timeframes to show it on; only its own when omitted."
    )


async def get_chart_state(env: ToolEnv) -> ToolOutput:
    """Read the chart the user is looking at.

    Symbol, exchange, timeframe, visible range, top-down stack, pinned
    indicators and every live annotation with its author and status.
    """
    sym, ex, _ = target(env)
    stack = env.settings.default_tf_stack(env.db)
    state = env.annotations.get_chart_state(env.db, env.user_id, sym, ex, topdown_stack=stack)
    if env.timeframe:
        state["active_timeframe"] = env.timeframe
    count = len(state.get("annotations") or [])
    return ToolOutput(state, summary=f"chart {sym} {ex} {state.get('timeframe')}: {count} drawings")


def _evidence(env: ToolEnv, evidence: list[str] | None) -> list[str]:
    """Evidence ids: successful data results of this answer only.

    A draw or render result only echoes what the model chose, so it can
    never be the evidence of a drawing (app/agents/tool_kinds.py), and ids
    from earlier answers are not in this answer's store.
    """
    known = env.evidence_ids()
    if not evidence:
        return known
    unknown = [rid for rid in evidence if rid not in known]
    if unknown:
        raise ToolError(
            f"evidence must be successful data results of this answer (get_ohlcv, "
            f"compute_indicator, the analysis tools, get_chart_state, get_quote); not usable: "
            f"{', '.join(unknown)}",
            hints={"known_result_ids": known},
        )
    return list(dict.fromkeys(evidence))


# Results whose numbers cannot confirm an image estimate: the chart state
# echoes the stored drawings, including the estimate itself.
_NOT_CONFIRMING: frozenset[str] = frozenset({"get_chart_state"})
MAX_SCANNED_NUMBERS = 200_000
PRICE_DECIMALS = 8


def price_key(time: int, price: float) -> tuple[int, float]:
    """The (time, price) key a map_image_to_chart candidate point is remembered by."""
    return int(time), round(float(price), PRICE_DECIMALS)


def data_prices(env: ToolEnv) -> set[float]:
    """Every number in this turn's data results (bounded), rounded like price_key."""
    found: set[float] = set()
    budget = [MAX_SCANNED_NUMBERS]

    def walk(node: object) -> None:
        if budget[0] <= 0:
            return
        if isinstance(node, bool):
            return
        if isinstance(node, int | float):
            budget[0] -= 1
            found.add(round(float(node), PRICE_DECIMALS))
        elif isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list | tuple):
            for value in node:
                walk(value)

    for result in env.store.all():
        if result.is_evidence and result.tool not in _NOT_CONFIRMING:
            walk(result.data)
    return found


def keep_image_estimates(env: ToolEnv, items: list[dict[str, Any]]) -> int:
    """Label candidate prices from map_image_to_chart as estimates; returns how many.

    A model that copies a candidate's price but leaves out (or changes)
    ``price_source`` would otherwise store an image estimate as a tool
    price. A price that also appears in a data result of this turn (a bar
    high from get_ohlcv, a swing from detect_swings) was confirmed and is
    left alone.
    """
    if not env.image_candidates:
        return 0
    confirmed: set[float] | None = None
    relabelled = 0
    for item in items:
        for point in item.get("points") or []:
            price = point.get("price")
            if price is None or point.get("price_source") == "estimated_image":
                continue
            key = price_key(point["time"], price)
            if key not in env.image_candidates:
                continue
            if confirmed is None:
                confirmed = data_prices(env)
            if key[1] in confirmed:
                continue
            point["price_source"] = "estimated_image"
            relabelled += 1
    return relabelled


async def draw_annotations(
    env: ToolEnv,
    annotations: list[AnnotationItem],
    timeframe: str | None = None,
    evidence: list[str] | None = None,
) -> ToolOutput:
    """Propose drawings on the chart. The user reviews them (accept, reject, correct).

    Every anchor time must be a real bar of the timeframe and every price
    must come from a tool result. Rejected items come back with hints
    (nearest bar times, allowed price range): fix them and call again.

    Args:
        annotations: The drawings to propose (at most 20 per call).
        timeframe: Timeframe the anchors belong to; defaults to the chart's.
        evidence: Data result ids of this answer the drawings rest on, for example
            ["tr_2"]; defaults to all successful data results of this answer.
    """
    if env.draw_calls >= env.limits.max_draw_calls:
        raise ToolError(
            f"the limit of {env.limits.max_draw_calls} draw calls for this answer is reached; "
            "tell the user which drawings were rejected and why"
        )
    if not annotations:
        raise ToolError("annotations must not be empty")
    if len(annotations) > 20:
        raise ToolError("at most 20 annotations per call")
    env.draw_calls += 1
    sym, ex, tf = target(env, None, None, timeframe)
    source = {
        "model": env.model_label or None,
        "run_id": env.run_id,
        # The message row stores run_id too, so result ids resolve per message.
        "evidence": _evidence(env, evidence),
    }
    items = [item.model_dump(exclude_none=True) for item in annotations]
    relabelled = keep_image_estimates(env, items)
    outcome = await env.annotations.propose(
        env.db, env.user_id, sym, ex, tf, items, source=source, author="agent"
    )
    created = [
        {
            "id": a["id"],
            "tool": a["tool"],
            "semantic": a["semantic"],
            "label": a.get("label"),
            "timeframe": a["timeframe"],
            "points": a["points"],
        }
        for a in outcome.get("created", [])
    ]
    rejected = list(outcome.get("rejected", []))
    env.annotations_created.extend(a["id"] for a in created)
    env.annotations_rejected.extend(rejected)
    env.emit(
        "annotations",
        {
            "created": [a["id"] for a in created],
            "rejected": [
                {"index": r.get("index"), "error": r.get("error"), "error_type": r.get("error_type")}
                for r in rejected
            ],
        },
    )
    notes = []
    if relabelled:
        notes.append(
            f"{relabelled} price(s) equal map_image_to_chart candidates that no data result "
            "of this answer confirms, so they are labelled estimated_image; check them with "
            "get_ohlcv or detect_swings and call confirm_annotation_prices"
        )
    if rejected:
        left = env.limits.max_draw_calls - env.draw_calls
        notes.append(
            f"{len(rejected)} item(s) rejected; read the hints, correct only those items and "
            f"call draw_annotations again ({left} call(s) left in this answer)"
        )
    return ToolOutput(
        {"created": created, "rejected": rejected, "timeframe": tf},
        summary=f"{len(created)} proposed, {len(rejected)} rejected",
        notes=notes,
    )


async def clear_agent_annotations(
    env: ToolEnv, timeframe: str | None = None, all_models: bool = False
) -> ToolOutput:
    """Remove agent proposals the user has not reviewed yet (accepted ones stay).

    Args:
        timeframe: Only on this timeframe; every timeframe when omitted.
        all_models: Also clear proposals made by other models; only this model's by default.
    """
    sym, ex, _ = target(env)
    cleared = env.annotations.clear_agent(
        env.db,
        env.user_id,
        sym,
        ex,
        timeframe,
        actor="agent",
        source_model=None if all_models else (env.model_label or None),
    )
    env.emit("chart_changed", {"reason": "annotations_cleared", "ids": cleared})
    return ToolOutput({"cleared": cleared}, summary=f"{len(cleared)} proposals cleared")


async def get_chart_screenshot(env: ToolEnv) -> ToolOutput:
    """Check whether a chart snapshot came with this message and was sent to you.

    When it was, the image is attached to the user's message: look at it there.
    """
    image = env.image
    if image is None:
        data = {"attached": False, "reason": "the user did not attach a chart snapshot"}
        return ToolOutput(data, summary="no snapshot this turn")
    if not env.vision_allowed:
        data = {
            "attached": False,
            "reason": env.vision_note or "the chosen model is not known to accept images",
        }
        return ToolOutput(data, summary="snapshot not sent (no vision model)")
    data = {
        "attached": True,
        "mime_type": image.mime_type,
        "width": image.width,
        "height": image.height,
        "note": "the snapshot is attached to the user's message; prices must still come "
        "from tools",
    }
    return ToolOutput(data, summary="snapshot attached to the message")


TOOLS = (get_chart_state, draw_annotations, clear_agent_annotations, get_chart_screenshot)
