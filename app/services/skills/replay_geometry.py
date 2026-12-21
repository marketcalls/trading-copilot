"""Geometry matching for skill replay: the user's final drawings against candidates.

Replay (app/services/skills/replay.py) asks one question per lesson: given
the bars the Analyst saw, would the analysis tools run with this skill's
parameters have drawn what the user finally accepted or edited, and would
they have left out what the user rejected? This module answers it for one
lesson's drawings and candidates. It is pure (no database, no clock), so the
same inputs always give the same result.

Three kinds of drawing are covered, the ones the deterministic analysis
tools can produce:

``zone``
    A ``zone`` drawing with semantic ``balance`` or ``consolidation``,
    compared with balance zones. Price edges (high and low) are compared in
    ATR units; the left edge in bars. The right edge is compared only when
    the user ended the zone inside the window: a zone dragged out to the
    right (projected into the future) says nothing about where the range
    ended, so judging it would punish every detected zone.
``level``
    A ``swing`` marker, or an ``hline`` meaning swing_high, swing_low,
    support, resistance or level, compared with confirmed swing points of
    the matching side (highs for swing_high and resistance, lows for
    swing_low and support, either for level). Time is compared for swing
    markers and swing_high or swing_low lines (the anchor is the swing
    bar); support, resistance and level lines are compared on price only
    (their anchor time is wherever the user clicked).
``trendline``
    A ``trendline`` or ``ray``, compared with lines through two consecutive
    swings of one side (lows for trend_up, highs for trend_down, either for
    trend and channel). The first anchor is compared on time and price; the
    second too when it lies inside the window, otherwise the target line's
    price projected at the candidate's second anchor is compared instead.

Scoring. Every compared quantity is a component with a distance (ATR units
for prices, bars for times) and a tolerance. A component inside its
tolerance earns full credit; past it the credit falls linearly to zero at
twice the tolerance. A target is matched when every component is inside
its tolerance; its score (partial credit) is the mean component credit of
the best candidate. Accepted targets are matched by a maximum one-to-one
assignment over the passing pairs (so drawing order never matters), and a
candidate serves one target only. A rejected target passes when no
candidate left over from the accepted ones matches it (the skill would not
have drawn what the user threw away; a candidate serving a kept drawing is
that drawing, not the rejected near-duplicate); its recorded ``closest``
score shows how near the nearest one came.

Rule check. Geometry alone cannot penalise a looser rule: a zone the user
rejected is seldom reproduced exactly by either version, so a version that
asks for fewer touches would pass it as well as a stricter one. When the
caller gives a ``rule`` (replay does for zones: the skill's balance rule
applied to the drawing itself, app/services/analysis/balance.py
``zone_rule_check``), a rejected zone also fails when the skill's rule would
accept it as a balance zone. The check is recorded on every zone target
(``rule``), accepted ones included, where it is shown but does not change
the outcome (an accepted zone is judged on the candidates).
"""

from __future__ import annotations

import bisect
import itertools
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from statistics import median
from typing import Any, Final, Literal

TargetKind = Literal["zone", "level", "trendline"]
Side = Literal["high", "low", "any"]
Outcome = Literal["accepted", "rejected"]

TARGET_KINDS: Final[tuple[str, ...]] = ("zone", "level", "trendline")
ZONE_SEMANTICS: Final[frozenset[str]] = frozenset({"balance", "consolidation"})
LEVEL_SIDES: Final[dict[str, Side]] = {
    "swing_high": "high",
    "resistance": "high",
    "swing_low": "low",
    "support": "low",
    "level": "any",
}
# Lines whose anchor bar is the swing itself, so its time means something.
TIMED_LEVELS: Final[frozenset[str]] = frozenset({"swing_high", "swing_low"})
SWING_HIGH_MARKERS: Final[frozenset[str]] = frozenset({"HH", "LH", "SH"})
SWING_LOW_MARKERS: Final[frozenset[str]] = frozenset({"HL", "LL", "SL"})
LINE_SIDES: Final[dict[str, Side]] = {
    "trend_up": "low",
    "trend_down": "high",
    "trend": "any",
    "channel": "any",
}
# Decimal places kept in recorded distances and scores (stable JSON).
DIGITS: Final = 4

Point = tuple[int, float]


@dataclass(frozen=True, slots=True)
class Tolerance:
    """How close counts as a match: prices in ATR units, times in bars."""

    price_atr: float = 0.5
    time_bars: int = 2

    def to_dict(self) -> dict[str, Any]:
        return {"price_atr": self.price_atr, "time_bars": self.time_bars}


@dataclass(frozen=True, slots=True)
class Target:
    """One of the user's final drawings in a lesson."""

    kind: TargetKind
    side: Side
    outcome: Outcome
    points: tuple[Point, ...]
    compare_time: bool = True
    annotation_id: str | None = None
    tool: str = ""
    semantic: str = ""
    timeframe: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "annotation_id": self.annotation_id,
            "kind": self.kind,
            "side": self.side,
            "outcome": self.outcome,
            "tool": self.tool,
            "semantic": self.semantic,
            "timeframe": self.timeframe,
            "points": [{"time": t, "price": round(p, 6)} for t, p in self.points],
        }


@dataclass(frozen=True, slots=True)
class Candidate:
    """A drawing the analysis tools produced with the skill's parameters."""

    kind: TargetKind
    side: Side
    points: tuple[Point, ...]
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "side": self.side,
            "source": self.source,
            "points": [{"time": t, "price": round(p, 6)} for t, p in self.points],
        }


@dataclass(frozen=True, slots=True)
class Frame:
    """The bar times of the replay window and the ATR unit prices are measured in."""

    times: tuple[int, ...]
    atr: float

    @property
    def last_index(self) -> int:
        return len(self.times) - 1

    @property
    def spacing(self) -> float:
        """The typical bar spacing in seconds (median, so gaps do not skew it)."""
        if len(self.times) < 2:
            return 1.0
        gaps = [b - a for a, b in itertools.pairwise(self.times) if b > a]
        return float(median(gaps)) if gaps else 1.0

    def index(self, ts: int) -> float:
        """The bar position of ``ts``: exact or nearest inside, extrapolated outside."""
        times = self.times
        if not times:
            return 0.0
        if ts <= times[0]:
            return (ts - times[0]) / self.spacing
        if ts >= times[-1]:
            return self.last_index + (ts - times[-1]) / self.spacing
        pos = bisect.bisect_left(times, ts)
        if times[pos] == ts:
            return float(pos)
        before, after = times[pos - 1], times[pos]
        return float(pos - 1 if ts - before <= after - ts else pos)


@dataclass(slots=True)
class Component:
    name: str
    distance: float
    unit: Literal["atr", "bars"]
    tolerance: float

    @property
    def passed(self) -> bool:
        return self.distance <= self.tolerance + 1e-9

    @property
    def credit(self) -> float:
        return credit(self.distance, self.tolerance)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "distance": round(self.distance, DIGITS),
            "unit": self.unit,
            "tolerance": self.tolerance,
            "credit": round(self.credit, DIGITS),
            "passed": self.passed,
        }


@dataclass(slots=True)
class Comparison:
    """One target against one candidate."""

    candidate: Candidate
    components: list[Component] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return bool(self.components) and all(c.passed for c in self.components)

    @property
    def score(self) -> float:
        if not self.components:
            return 0.0
        return sum(c.credit for c in self.components) / len(self.components)

    def rank(self) -> tuple[bool, float]:
        return (self.passed, self.score)


RuleCheck = Callable[["Target"], Mapping[str, Any] | None]


@dataclass(slots=True)
class TargetResult:
    target: Target
    passed: bool
    score: float
    best: Comparison | None = None
    reason: str = ""
    rule: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            **self.target.to_dict(),
            "passed": self.passed,
            "score": round(self.score, DIGITS),
            "reason": self.reason,
        }
        if self.rule is not None:
            out["rule"] = dict(self.rule)
        if self.best is not None:
            out["closest"] = {
                "candidate": self.best.candidate.to_dict(),
                "score": round(self.best.score, DIGITS),
                "matched": self.best.passed,
                "components": [c.to_dict() for c in self.best.components],
            }
        else:
            out["closest"] = None
        return out


def credit(distance: float, tolerance: float) -> float:
    """Full credit inside the tolerance, falling linearly to zero at twice the tolerance."""
    if distance <= tolerance + 1e-9:
        return 1.0
    if tolerance <= 0:
        return 0.0
    return max(0.0, 1.0 - (distance - tolerance) / tolerance)


# Targets from lesson drawings.


def _points(raw: Any) -> tuple[Point, ...]:
    out: list[Point] = []
    for point in raw or []:
        if not isinstance(point, Mapping):
            continue
        try:
            ts, price = int(point["time"]), float(point["price"])
        except (KeyError, TypeError, ValueError):
            continue
        out.append((ts, price))
    return tuple(out)


def target_from_drawing(
    drawing: Mapping[str, Any],
    outcome: Outcome,
    *,
    annotation_id: str | None = None,
    timeframe: str | None = None,
) -> Target | None:
    """A Target for a drawing snapshot ({tool, semantic, points, timeframe}), or None.

    None for drawings replay does not cover (vertical lines, text, targets,
    supply or demand zones) and for drawings without usable points.
    """
    tool = str(drawing.get("tool") or "")
    semantic = str(drawing.get("semantic") or "")
    points = _points(drawing.get("points"))
    frame_tf = timeframe or (str(drawing["timeframe"]) if drawing.get("timeframe") else None)
    common = {
        "outcome": outcome,
        "annotation_id": annotation_id,
        "tool": tool,
        "semantic": semantic,
        "timeframe": frame_tf,
    }
    if tool == "zone" and semantic in ZONE_SEMANTICS and len(points) >= 2:
        (t1, p1), (t2, p2) = points[0], points[1]
        left, right = sorted((t1, t2))
        high, low = max(p1, p2), min(p1, p2)
        return Target(kind="zone", side="any", points=((left, high), (right, low)), **common)
    if tool == "hline" and semantic in LEVEL_SIDES and points:
        return Target(
            kind="level",
            side=LEVEL_SIDES[semantic],
            points=points[:1],
            compare_time=semantic in TIMED_LEVELS,
            **common,
        )
    if tool == "swing" and points:
        if semantic in SWING_HIGH_MARKERS:
            side: Side = "high"
        elif semantic in SWING_LOW_MARKERS:
            side = "low"
        else:
            return None
        return Target(kind="level", side=side, points=points[:1], **common)
    if tool in ("trendline", "ray") and semantic in LINE_SIDES and len(points) >= 2:
        ordered = tuple(sorted(points[:2]))
        return Target(kind="trendline", side=LINE_SIDES[semantic], points=ordered, **common)
    return None


# Candidates from analysis results.


def zone_candidates(zones: Sequence[Any]) -> list[Candidate]:
    """Balance zones (app.services.analysis.models.Zone) as candidates."""
    return [
        Candidate(
            kind="zone",
            side="any",
            points=((int(z.start_time), float(z.high)), (int(z.end_time), float(z.low))),
            source="detect_balance_zones",
        )
        for z in zones
    ]


def level_candidates(swings: Sequence[Any]) -> list[Candidate]:
    """Confirmed swings (app.services.analysis.models.Swing) as level candidates."""
    return [
        Candidate(
            kind="level",
            side="high" if s.kind == "high" else "low",
            points=((int(s.time), float(s.price)),),
            source="detect_swings",
        )
        for s in swings
    ]


def line_candidates(swings: Sequence[Any]) -> list[Candidate]:
    """Lines through two consecutive swings of the same side."""
    out: list[Candidate] = []
    for side in ("low", "high"):
        same = [s for s in swings if s.kind == side]
        for first, second in itertools.pairwise(same):
            out.append(
                Candidate(
                    kind="trendline",
                    side=side,  # type: ignore[arg-type]
                    points=(
                        (int(first.time), float(first.price)),
                        (int(second.time), float(second.price)),
                    ),
                    source="detect_swings",
                )
            )
    out.sort(key=lambda c: (c.points[0][0], c.side))
    return out


# Comparison.


def _price(name: str, a: float, b: float, frame: Frame, tol: Tolerance) -> Component:
    return Component(name, abs(a - b) / frame.atr, "atr", tol.price_atr)


def _time(name: str, a: float, b: float, tol: Tolerance) -> Component:
    return Component(name, abs(a - b), "bars", float(tol.time_bars))


def _sides_agree(target: Target, candidate: Candidate) -> bool:
    return target.side == "any" or candidate.side == target.side


def compare(target: Target, candidate: Candidate, frame: Frame, tol: Tolerance) -> Comparison:
    """Every component of ``target`` against ``candidate`` (same kind and side assumed)."""
    out = Comparison(candidate=candidate)
    comps = out.components
    if target.kind == "zone":
        (t_left, t_high), (t_right, t_low) = target.points
        (c_left, c_high), (c_right, c_low) = candidate.points
        comps.append(_price("high", t_high, c_high, frame, tol))
        comps.append(_price("low", t_low, c_low, frame, tol))
        comps.append(_time("start_time", frame.index(t_left), frame.index(c_left), tol))
        right = frame.index(t_right)
        # An open-ended zone (dragged to the right edge or beyond) is not judged on its end.
        if right <= frame.last_index - tol.time_bars:
            comps.append(_time("end_time", right, frame.index(c_right), tol))
    elif target.kind == "level":
        (t_time, t_price), (c_time, c_price) = target.points[0], candidate.points[0]
        comps.append(_price("price", t_price, c_price, frame, tol))
        if target.compare_time:
            comps.append(_time("time", frame.index(t_time), frame.index(c_time), tol))
    else:
        (t1, p1), (t2, p2) = target.points
        (c1, q1), (c2, q2) = candidate.points
        comps.append(_price("price_1", p1, q1, frame, tol))
        comps.append(_time("time_1", frame.index(t1), frame.index(c1), tol))
        if frame.index(t2) <= frame.last_index:
            comps.append(_price("price_2", p2, q2, frame, tol))
            comps.append(_time("time_2", frame.index(t2), frame.index(c2), tol))
        else:
            # A ray drawn into the future: compare the line itself at the candidate's anchor.
            span = frame.index(t2) - frame.index(t1)
            slope = (p2 - p1) / span if span else 0.0
            projected = p1 + slope * (frame.index(c2) - frame.index(t1))
            comps.append(_price("price_2", projected, q2, frame, tol))
    return out


def _best(
    target: Target,
    candidates: Sequence[Candidate],
    frame: Frame,
    tol: Tolerance,
    used: set[int] | None = None,
) -> tuple[int | None, Comparison | None]:
    best_index: int | None = None
    best: Comparison | None = None
    for index, candidate in enumerate(candidates):
        if used is not None and index in used:
            continue
        if candidate.kind != target.kind or not _sides_agree(target, candidate):
            continue
        result = compare(target, candidate, frame, tol)
        # Strictly better only: the earliest candidate wins a tie (deterministic).
        if best is None or result.rank() > best.rank():
            best_index, best = index, result
    return best_index, best


def _assign(
    targets: Sequence[Target],
    candidates: Sequence[Candidate],
    frame: Frame,
    tol: Tolerance,
) -> dict[int, tuple[int, Comparison]]:
    """Accepted target position -> (candidate index, comparison), one candidate per target.

    A maximum matching over the passing target-candidate pairs (augmenting
    paths; at most MAX_TARGETS_PER_LESSON targets, so this is cheap), so
    whether a lesson passes never depends on the order the drawings were
    made in. Targets with the fewest passing candidates are placed first
    and each target tries its candidates best score first, then by index,
    so the result is deterministic.
    """
    edges: dict[int, list[tuple[int, Comparison]]] = {}
    for position, target in enumerate(targets):
        if target.outcome != "accepted":
            continue
        passing = []
        for index, candidate in enumerate(candidates):
            if candidate.kind != target.kind or not _sides_agree(target, candidate):
                continue
            result = compare(target, candidate, frame, tol)
            if result.passed:
                passing.append((index, result))
        passing.sort(key=lambda pair: (-pair[1].score, pair[0]))
        edges[position] = passing
    owner: dict[int, int] = {}  # candidate index -> target position

    def place(position: int, seen: set[int]) -> bool:
        for index, _ in edges[position]:
            if index in seen:
                continue
            seen.add(index)
            if index not in owner or place(owner[index], seen):
                owner[index] = position
                return True
        return False

    for position in sorted(edges, key=lambda p: (len(edges[p]), p)):
        place(position, set())
    out: dict[int, tuple[int, Comparison]] = {}
    for index, position in owner.items():
        comparison = next(c for i, c in edges[position] if i == index)
        out[position] = (index, comparison)
    return out


def evaluate(
    targets: Sequence[Target],
    candidates: Sequence[Candidate],
    frame: Frame,
    tol: Tolerance,
    rule: RuleCheck | None = None,
) -> list[TargetResult]:
    """One result per target, in the targets' order (``rule``: see the module docstring)."""
    results: dict[int, TargetResult] = {}
    assigned = _assign(targets, candidates, frame, tol)
    used = {index for index, _ in assigned.values()}
    for position, target in enumerate(targets):
        if target.outcome != "accepted":
            continue
        if position in assigned:
            _, best = assigned[position]
            results[position] = TargetResult(target, True, best.score, best, "matched")
            continue
        _, closest = _best(target, candidates, frame, tol, used)
        if closest is None:
            _, closest = _best(target, candidates, frame, tol)
        if closest is None:
            results[position] = TargetResult(
                target, False, 0.0, None, f"the skill produced no {target.kind} candidate"
            )
        else:
            results[position] = TargetResult(
                target, False, closest.score, closest, "closest candidate is outside the tolerance"
            )
    for position, target in enumerate(targets):
        if target.outcome != "rejected":
            continue
        # A candidate already serving a kept drawing is that drawing, not a
        # redraw of the rejected near-duplicate next to it.
        _, best = _best(target, candidates, frame, tol, used)
        check = rule(target) if rule is not None and target.kind == "zone" else None
        if best is not None and best.passed:
            results[position] = TargetResult(
                target, False, 0.0, best, "the skill draws what the user rejected", check
            )
        elif check is not None and check.get("endorsed"):
            results[position] = TargetResult(
                target,
                False,
                0.0,
                best,
                "the skill's rule accepts the zone the user rejected",
                check,
            )
        else:
            results[position] = TargetResult(
                target, True, 1.0, best, "the skill leaves out what the user rejected", check
            )
    if rule is not None:
        for position, target in enumerate(targets):
            if target.outcome == "accepted" and target.kind == "zone":
                results[position].rule = rule(target)
    return [results[i] for i in range(len(targets))]
