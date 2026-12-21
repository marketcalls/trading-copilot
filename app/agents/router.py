"""Deterministic intent routing of chat turns: Analyst, Reflection, Skill-builder or Research.

The Analyst stays at the front: every chat message goes to it unless the
user clearly asks to reflect on what was learned ("reflect on what you
learned", "turn your learnings into rules", "/reflect"). Those go to the
Reflection agent, whose output reaches the user as proposals plus a short
summary in the chat answer. Since Phase 8 a clear request to build skills
("build skills from your recent learnings", "turn my lessons into skills",
"/build-skills") goes to the Skill-builder agent instead; it is checked
before the reflection patterns, which also know the word "skill". Like
reflection, it needs the word itself plus a building verb and (except for
the bare command) a learning source, so trading phrases ("build a
position", "what skills do you have", "use the balance skill") stay with
the Analyst.

Why not an Agno Team (route mode) in Agno 3.0.5? The source was read
(agno/team/_default_tools.py, _response.py, mode.py) and routing stays ours:

* a Team leader is a model call of its own before any member runs, so each
  turn would spend an extra plan request just to decide where to go;
* the choice would be the model's, so a chart question could land on the
  Reflection agent (which files proposals) or a reflection request on the
  Analyst; a few anchored patterns decide this exactly and testably;
* the Team streams ``TeamRunEvent`` frames with member events nested
  inside, which neither the chat runner's consumer nor the run persistence
  understands, and member delegation runs through the leader's tool call,
  so the per-turn tool binding and the two separate allow-lists
  (app/agents/safety.py) would be mixed under one leader;
* streaming itself would work (member runs use ``arun(stream=True)`` when the
  team streams), but the team's optional helpers (follow-ups, parser and
  output models, session names) call ``model.response()`` without
  streaming, which plan models refuse; they are off by default, but one
  setting would break plan users.

Phase 9 adds the Research agent (OpenAlgo data across several instruments,
no web). A message goes to it only on a clear research request, checked
after the skill and reflection patterns: "/research ...", comparing two or
more named instruments ("compare RELIANCE, TCS and INFY", "HDFCBANK vs
ICICIBANK", "which is stronger, NIFTY or BANKNIFTY?"), relative strength
against something ("relative strength of TCS vs NIFTY"; the RSI indicator,
"relative strength index", is left alone), sector moves, market breadth,
a watchlist scan, quotes for several symbols, and listing expiry dates.
Chart words keep a message with the Analyst: "compare the weekly and daily
trend", "compare this zone with the last one", "price vs volume", "will it
hold until expiry" and the like (tests/unit/test_router_research.py holds
the table of both kinds). The research answer is the same structured brief
with blocks, so the runner runs it through the Analyst's turn machinery
with the Research agent's model, instructions and tools.

So the runner asks :func:`route` first and hands reflection requests to
:func:`run_reflection_turn` and skill requests to
:func:`run_skill_builder_turn`; everything else runs the Analyst as before.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy.orm import Session

from app.agents import persistence, sse

if TYPE_CHECKING:
    from app.agents.runner import ActiveTurn, Emit, RunnerDeps, TurnRequest

logger = logging.getLogger(__name__)


class Route(StrEnum):
    ANALYST = "analyst"
    REFLECTION = "reflection"
    SKILL_BUILDER = "skill_builder"
    RESEARCH = "research"


# Longer messages are analysis requests that happen to mention learning.
MAX_ROUTED_CHARS: Final = 300

# Learning objects. Plain "correction", "feedback", "consolidate" and
# "summarize" are everyday trading words (a price correction, a stock that
# consolidates, "summarize the corrections in this downtrend"), so they never
# route on their own: a correction counts only when it is the user's own
# ("my corrections", "the corrections I made").
_LEARN = (
    r"(?:learn(?:ed|t|ings?)?|lessons?|taught|teachings?"
    r"|(?:my|our|your)\s+(?:own\s+)?corrections?"
    r"|(?:the\s+)?corrections?\s+(?:i|we)\s+(?:made|gave|did)"
    r"|what\s+(?:i|we)\s+(?:taught|corrected|showed)(?:\s+you)?)"
)
# "review" is left out on purpose: "review my last correction" is a chart question.
_REFLECT = r"(?:reflect(?:ion)?|generali[sz]e|distil+)"
# Whole words only: "a skill-based level" or "rule-of-thumb zone" names a chart object.
_RULES = r"(?:rules?|best[ -]practices?|memor(?:y|ies)|preferences?|skills?|proposals?)(?![-\w])"
_PRONOUN = r"(?:it|them|that|those|this|these)"

_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        # A slash command.
        r"^\s*/reflect\b",
        # The bare word, alone: "reflect", "please reflect now.", "reflection".
        r"^\s*(?:please\s+)?(?:reflect(?:ion)?)(?:\s+now)?\s*[.!]*\s*$",
        # "reflect on what you learned", "reflect on recent learnings",
        # "generalise your lessons", "reflect on my corrections".
        rf"\b{_REFLECT}\b(?:\s+\w+){{0,5}}?\s+{_LEARN}\b",
        # "turn / convert / make your learnings into rules".
        rf"\b(?:turn|convert|make|transform|summari[sz]e)\b(?:\s+\w+){{0,4}}?\s+{_LEARN}\s+"
        rf"(?:\w+\s+){{0,2}}?(?:into|to|as)\s+(?:\w+\s+){{0,2}}?{_RULES}\b",
        # "propose rules from my lessons", "build best practices from the corrections I made".
        rf"\b(?:propose|extract|build|create|draft|derive|suggest)\b(?:\s+\w+){{0,3}}?\s+"
        rf"{_RULES}\s+(?:from|based on|out of)\s+(?:\w+\s+){{0,3}}?{_LEARN}\b",
        # "review your lessons and suggest rules": a learning object, then a
        # request for rules in the same message.
        rf"\b{_LEARN}\b.{{0,80}}?\b(?:suggest|propose|draft|derive|extract|write)\b"
        rf"(?:\s+\w+){{0,3}}?\s+{_RULES}\b",
        # "what have you learned? turn it into rules", "what did you learn? write it up as rules".
        rf"\bwhat\s+(?:have\s+|did\s+)?you\s+(?:learned|learnt|learn)\b.*"
        rf"\b(?:into|as)\s+(?:\w+\s+){{0,2}}?{_RULES}\b",
        # "... what you learned ... turn them into rules" in either order.
        rf"\b(?:turn|convert|make)\s+{_PRONOUN}\s+(?:\w+\s+){{0,2}}?into\s+"
        rf"(?:\w+\s+){{0,2}}?{_RULES}\b.*\b{_LEARN}\b",
    )
)

# "don't reflect", "no need to reflect": the user said not to.
_NEGATION: Final = re.compile(
    r"\b(?:don'?t|do not|never|no need to|stop|without)\s+(?:\w+\s+){0,2}?"
    r"(?:reflect|generali[sz]e|turn|convert|propose|extract)\b",
    re.IGNORECASE,
)


# Phase 8: what skills are built from (learning objects plus approved knowledge).
_SOURCE = (
    rf"(?:{_LEARN}|best[ -]practices?|memor(?:y|ies)|(?:skill\s+)?drafts?|knowledge"
    r"|what\s+you(?:'ve|\s+have)?\s+(?:learned|learnt))"
)
_BUILD = (
    r"(?:build|create|draft|make|generate|write|derive|distil+|extract|propose|suggest"
    r"|update|refine|improve)"
)
# "skill" as its own word: not "skill-based" or "skillful".
_SKILLS = r"skills?(?![-\w])"
# What may stand between the verb and "skills": determiners and a few
# adjectives only. Anything else ("make the zones using skills from ...")
# means the verb's object is a chart task, which the Analyst handles.
_SKILL_DET = (
    r"(?:(?:some|new|more|my|the|your|our|a\s+few|a\s+couple\s+of|an?|few|better|fresh|"
    r"updated|improved|own)\s+){0,3}"
)

_SKILL_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        # A slash command: "/build-skills", "/build_skills", "/buildskills".
        r"^\s*/build[-_]?skills\b",
        # The bare request, alone: "build skills", "please build new skills now."
        rf"^\s*(?:please\s+)?(?:build|create|draft|generate)\s+"
        rf"(?:(?:some|new|more|my|the|your)\s+)?{_SKILLS}(?:\s+now)?\s*[.!]*\s*$",
        # "build skills from your recent learnings", "refine my skills based on the lessons".
        # "skills" follows the verb directly (determiners aside), so "update the zones
        # using skills from my lessons" (an analysis request) is not matched.
        rf"\b{_BUILD}\s+{_SKILL_DET}{_SKILLS}\s+(?:from|based on|out of|using)\s+"
        rf"(?:\w+\s+){{0,3}}?{_SOURCE}",
        # "turn my lessons into skills", "convert the skill drafts to skills".
        rf"\b(?:turn|convert|make|transform)\b(?:\s+\w+){{0,4}}?\s+{_SOURCE}\s+"
        rf"(?:\w+\s+){{0,2}}?(?:into|to|as)\s+(?:\w+\s+){{0,2}}?{_SKILLS}\b",
        # Addressed to the Skill builder by name: "Skill builder: draft ...".
        r"^\s*/?skill[-_ ]?builder\b\s*[:,]",
        # A new version of a skill: "draft a new version (v2) of the skill ...",
        # "create v3 of my skill weekly-zones". Only a version *of a skill*.
        rf"\b{_BUILD}\s+(?:an?\s+)?(?:new\s+)?(?:version|v\d+)\b(?:\s*\(\s*v?\d+\s*\))?"
        rf"\s+of\s+(?:(?:the|my|your|this|that|our)\s+)?{_SKILLS}",
    )
)

# "don't build skills yet", "no need to create skills", "I don't want you to build
# skills from my lessons": a negation up to 30 characters before the verb.
# "don't forget to" and "don't hesitate to" are encouragements, not refusals.
_SKILL_NEGATION: Final = re.compile(
    r"\b(?:don'?t|do not|never|no need to|stop|without)\b(?!\s+(?:forget|hesitate)\b)"
    r".{0,30}?\b(?:build|create|draft|make|generate|turn|convert|refine|update)\b",
    re.IGNORECASE,
)


# Phase 9: research intents.

# Words that make a "compare X and Y" or "X vs Y" a chart question: determiners,
# pronouns, timeframes, chart objects, indicators and price fields. A compared
# item that starts with one of these is not an instrument.
_CHART_WORDS_TEXT: Final = (
    # Determiners, pronouns and question words.
    "a an the this that these those my our your its their it them both each all "
    "one what how which is are and or with vs versus to current previous prior "
    "last next recent earlier later new old other same first second third upper "
    "lower left right today today's yesterday yesterday's now then "
    # Timeframes.
    "weekly daily monthly hourly intraday w d m h 1h 2h 4h 1m 3m 5m 10m 15m 30m "
    "75m week weeks month months day days hour hours session sessions timeframe "
    "timeframes tf year years quarter quarters "
    # Chart objects and analysis words.
    "trend trends zone zones swing swings level levels high highs low lows close "
    "closes open opens price prices volume volumes candle candles bar bars move "
    "moves rally pullback drop breakout breakdown structure chart charts drawing "
    "drawings line lines trendline trendlines support resistance balance range "
    "ranges pattern patterns setup setups box base gap gaps pivot pivots wick "
    "wicks body momentum strength weakness bulls bears buyers sellers trade entry "
    "exit stop target risk reward correction consolidation accumulation "
    "distribution demand supply hh hl lh ll ohlc ohlcv "
    # Trading dichotomies and candle patterns: "long vs short", "bull vs bear
    # case", "hammer vs doji" and "spring vs upthrust" are chart questions.
    "long short longs shorts bull bear bullish bearish buy sell buying selling "
    "buyer seller upside downside uptrend downtrend uptrends downtrends up down "
    "hammer doji engulfing harami star spring upthrust shakeout scenario "
    "scenarios case cases bias pressure view outlook "
    # Weekdays: "compare Monday and Friday" is about this chart's sessions.
    "monday tuesday wednesday thursday friday saturday sunday mon tue wed thu fri "
    # Indicators.
    "ema sma wma rsi macd atr adx vwap bollinger stoch stochastic supertrend obv "
    "cci indicator indicators oscillator"
)
CHART_WORDS: Final[frozenset[str]] = frozenset(_CHART_WORDS_TEXT.split())

# What separates the compared items.
_CONNECTOR: Final = re.compile(
    r"\s*(?:,|&|\band\b|\bwith\b|\bvs\.?|\bversus\b|\bto\b|\bor\b)\s*", re.I
)
_SYMBOL_WORD: Final = re.compile(r"^[a-z][a-z0-9&._:-]{1,30}$", re.I)
# The Analyst's own drawing labels ([B1] balance zone, [M2] memory, [S3] skill,
# runner._LABEL_RE) and pivot levels (R1, S2, P): "compare B1 and B2" is about
# this chart's drawings, which only the Analyst can see.
_LABEL_WORD: Final = re.compile(r"^[bmsrp]\d{1,3}$", re.I)
# An indicator with its period glued on: "EMA20", "RSI14", "SMA200".
_INDICATOR_PERIOD: Final = re.compile(
    r"^(?:ema|sma|wma|hma|dema|tema|rsi|macd|atr|adx|vwap|cci|obv|mfi|roc|stoch|bb)\d+$",
    re.I,
)
_RESEARCH_NEGATION: Final = re.compile(
    r"\b(?:don'?t|do not|never|no need to|without)\s+(?:\w+\s+){0,2}?"
    r"(?:compare|research|rank|scan)\b",
    re.I,
)


def _first_word(part: str) -> str:
    words = part.strip(" ?.!;:'\"()[]").split()
    return words[0].strip("?.!;:'\"()[]").lower() if words else ""


def is_instrument_word(word: str) -> bool:
    """Whether ``word`` may name an instrument: symbol-like and not a chart or filler word."""
    cleaned = word.strip("?.!;:'\"()[],")
    return (
        bool(_SYMBOL_WORD.match(cleaned))
        and cleaned.lower() not in CHART_WORDS
        and not _LABEL_WORD.match(cleaned)
        and not _INDICATOR_PERIOD.match(cleaned)
    )


def _named_items(segment: str) -> int:
    """How many connector-separated items of ``segment`` start with an instrument word."""
    parts = [p for p in _CONNECTOR.split(segment) if p.strip()]
    return sum(1 for p in parts if is_instrument_word(_first_word(p)))


def _compare_request(text: str) -> bool:
    """ "compare X and Y" / "comparison of X, Y and Z": every leading item is an instrument."""
    match = re.search(
        r"\b(?:compare|comparison\s+(?:of|between)|compare\s+between)\s+(.+)", text, re.I
    )
    if match is None:
        return False
    # The items end at the first sentence end or a phrase such as "over the last month".
    segment = re.split(
        r"[?.!;]|\b(?:over|on|in|for|during|since|from|by|using)\b",
        match.group(1),
        maxsplit=1,
        flags=re.I,
    )[0]
    parts = [p for p in _CONNECTOR.split(segment) if p.strip()]
    if len(parts) >= 2:
        return all(is_instrument_word(_first_word(p)) for p in parts[:2])
    return _spaced_symbols(segment) >= 2


def _spaced_symbols(segment: str) -> int:
    """Symbols listed with spaces only, at the end: "the IT stocks TCS INFY WIPRO".

    Only words typed in capitals count (that is how symbols are written), so
    lower-case prose such as "daily weekly" never forms a list.
    """
    run = 0
    for word in reversed(segment.split()):
        cleaned = word.strip("?.!;:'\"()[],")
        if cleaned.isupper() and is_instrument_word(cleaned):
            run += 1
        else:
            break
    return run


def _compared_to_request(text: str) -> bool:
    """ "How is RELIANCE doing compared to TCS?" and "Is TCS stronger than INFY?"."""
    for match in re.finditer(
        r"([\w&.:-]+)\s+(?:(?:is|was)\s+)?(?:(?:doing|performing|trading|moving|faring)\s+)?"
        r"(?:compared|relative)\s+(?:to|with|against)\s+([\w&.:-]+)",
        text,
        re.I,
    ):
        if is_instrument_word(match.group(1)) and is_instrument_word(match.group(2)):
            return True
    for match in re.finditer(
        r"\b(?:is|are|was)\s+([\w&.:-]+)\s+(?:(?:still|really|now)\s+)?"
        r"(?:stronger|weaker|outperform\w*|underperform\w*|beating|lagging|leading)\s+"
        r"(?:than\s+)?([\w&.:-]+)",
        text,
        re.I,
    ):
        if is_instrument_word(match.group(1)) and is_instrument_word(match.group(2)):
            return True
    return False


def _versus_request(text: str) -> bool:
    """ "RELIANCE vs TCS": the words on both sides of vs or versus are instruments."""
    for match in re.finditer(r"([\w&.:-]+)\s+(?:vs\.?|versus)\s+([\w&.:-]+)", text, re.I):
        if is_instrument_word(match.group(1)) and is_instrument_word(match.group(2)):
            return True
    return False


_RANK_WORDS: Final = (
    r"(?:stronger|strongest|weaker|weakest|better|best|worse|worst|outperform\w*|"
    r"underperform\w*|leading|lagging|leader|laggard)"
)


def _which_request(text: str) -> bool:
    """ "which is stronger, NIFTY or BANKNIFTY?": a ranking question over two named items.

    Also "which of TCS, INFY and WIPRO is outperforming?", items first.
    """
    listed = re.search(
        rf"\bwhich\s+(?:of|among|amongst|between)\s+(.+?)\s+(?:is|are|has|have|looks?)\b"
        rf".{{0,30}}?\b{_RANK_WORDS}\b",
        text,
        re.I,
    )
    if listed is not None and _named_items(listed.group(1)) >= 2:
        return True
    before = re.search(rf"([^?.!;]+?)[\s,:-]+which\b.{{0,30}}?\b{_RANK_WORDS}\b", text, re.I)
    if before is not None and _named_items(before.group(1)) >= 2:
        parts = [p for p in _CONNECTOR.split(before.group(1)) if p.strip()]
        # Two items only, each a single word: not a sentence that happens to end in names.
        if len(parts) == 2 and all(len(p.split()) == 1 for p in parts):
            return True
    match = re.search(rf"\bwhich\b.{{0,40}}?\b{_RANK_WORDS}\b[\s,:-]*(.*)", text, re.I)
    if match is None:
        return False
    segment = re.split(
        r"[?.!;]|\b(?:over|on|in|for|during|since|from|by)\b",
        match.group(1),
        maxsplit=1,
        flags=re.I,
    )[0]
    segment = re.sub(r"^(?:of|among|between|amongst)\s+", "", segment.strip(), flags=re.I)
    return _named_items(segment) >= 2


def _quotes_request(text: str) -> bool:
    """ "quotes for RELIANCE, TCS and INFY": quotes or prices of two or more instruments."""
    match = re.search(r"\b(?:quotes?|prices?|ltps?|last\s+prices?)\s+(?:of|for)\s+(.+)", text, re.I)
    if match is None:
        return False
    segment = re.split(r"[?.!;]", match.group(1), maxsplit=1)[0]
    return _named_items(segment) >= 2


def _rank_request(text: str) -> bool:
    """ "rank RELIANCE, TCS and INFY by performance": a ranking of two or more instruments."""
    match = re.search(r"\b(?:rank|sort|order)\s+(.+?)\s+by\b", text, re.I)
    return match is not None and _named_items(match.group(1)) >= 2


_RESEARCH_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        # A slash command.
        r"^\s*/research\b",
        # Relative strength against something, but never the RSI indicator.
        r"\brelative\s+strength\b(?!\s+index)(?:\s+\w+){0,4}?\s+"
        r"(?:vs\.?|versus|against|compared|relative\s+to|across|among|between|of\s+\w+\s+"
        r"(?:vs\.?|versus|against|to))\b",
        r"\b(?:rank|ranking|rs)\b.{0,40}\b(?:by\s+)?relative\s+strength\b(?!\s+index)",
        # Sector moves and rotation.
        r"\bsectors?(?:al)?\b.{0,40}\b(?:moves?|moving|movers?|performance|performing|"
        r"leading|lagging|leaders?|laggards?|rotation|strongest|weakest|outperform\w*|"
        r"underperform\w*|doing|heat\s*map|ranking|rank)\b",
        r"\b(?:which|what|how|top|best|worst|strongest|weakest)\b.{0,30}\bsectors?\b",
        r"\bsector\s+rotation\b",
        # Market breadth: "breadth" alone ("breadth of this candle") is a chart word.
        r"\bmarket\s+breadth\b",
        r"\bbreadth\b.{0,40}\b(?:advances?|declines?|advancers?|decliners?|watch\s*-?\s*list|"
        r"index|indices|nifty|sectors?|stocks)\b",
        r"\b(?:advances?|declines?|advancers?|decliners?|watch\s*-?\s*list|index|indices|"
        r"sectors?|stocks)\b.{0,40}\bbreadth\b",
        r"\badvances?\s*(?:/|-|and|vs\.?|versus)\s*declines?\b",
        r"\badvance[\s-]+decline\b",
        # A watchlist scan.
        r"\b(?:scan|screen|rank|compare|across|check|review|sort)\b.{0,30}\bwatch\s*-?\s*list\b",
        r"\bwatch\s*-?\s*list\b.{0,40}\b(?:strongest|weakest|movers?|ranked|ranking|"
        r"performance|compare|comparison|breadth|leaders?|laggards?)\b",
        # Expiry dates, never "until expiry" or "near expiry".
        r"\bexpir(?:y|ies)\s+dates?\b",
        r"\b(?:next|upcoming|available|listed|all|list(?:\s+the)?|show(?:\s+me)?(?:\s+the)?)\s+"
        r"(?:\w+\s+){0,2}?expir(?:y|ies)\b(?!\s+(?:day|move|effect))",
        r"\bwhen\s+is\s+(?:the\s+)?(?:next\s+)?(?:\w+\s+){0,3}?expiry\b",
        r"\bexpiries\b",
    )
)


# A drawing request: the Research agent cannot draw, so the Analyst keeps it
# ("draw the zone. sector rotation aside, where is support?").
_DRAWING_REQUEST: Final = re.compile(
    r"\b(?:draw|mark|plot|annotate|highlight|sketch)\b(?!\s+(?:up\s+)?(?:a\s+)?(?:comparison|list|table))",
    re.I,
)
# A topic set aside: "sector rotation aside", "ignoring breadth", "apart from sectors".
_SET_ASIDE: Final = re.compile(
    r"\b(?:sectors?|sector\s+rotation|breadth|expir(?:y|ies)|watch\s*-?\s*list)\s+aside\b|"
    r"\b(?:ignoring|ignore|apart\s+from|leaving\s+aside|setting\s+aside|forget(?:ting)?)\s+"
    r"(?:the\s+)?(?:sectors?|sector\s+rotation|breadth|expir(?:y|ies)|watch\s*-?\s*list)\b",
    re.I,
)


def is_research_text(cleaned: str) -> bool:
    """Whether a (whitespace-collapsed) message is a clear research request."""
    if _RESEARCH_NEGATION.search(cleaned) or _SET_ASIDE.search(cleaned):
        return False
    if _DRAWING_REQUEST.search(cleaned) and not cleaned.lstrip().lower().startswith("/research"):
        return False
    if any(pattern.search(cleaned) for pattern in _RESEARCH_PATTERNS):
        return True
    return (
        _compare_request(cleaned)
        or _versus_request(cleaned)
        or _compared_to_request(cleaned)
        or _which_request(cleaned)
        or _quotes_request(cleaned)
        or _rank_request(cleaned)
    )


def route(text: str | None, *, has_attachments: bool = False, teach: bool = False) -> Route:
    """Where a chat message goes. Reflection, skill building or research only on a clear request.

    Messages with image attachments always go to the Analyst: the images
    belong to the lesson being taught, and only the Analyst reads them. In
    Teach mode (``teach``) a message is a note to capture as a lesson, which
    only the Analyst does, so research routing is off (an explicit
    ``/research`` still works); reflection and skill building stay available.
    """
    if not text or has_attachments:
        return Route.ANALYST
    cleaned = " ".join(text.split())
    if len(cleaned) > MAX_ROUTED_CHARS:
        return Route.ANALYST
    if any(pattern.search(cleaned) for pattern in _SKILL_PATTERNS):
        # "no need to create skills from the lessons" is not a reflection request either.
        return Route.ANALYST if _SKILL_NEGATION.search(cleaned) else Route.SKILL_BUILDER
    if not _NEGATION.search(cleaned) and any(pattern.search(cleaned) for pattern in _PATTERNS):
        return Route.REFLECTION
    if teach and not cleaned.lower().startswith("/research"):
        return Route.ANALYST
    if is_research_text(cleaned):
        return Route.RESEARCH
    return Route.ANALYST


def is_reflection_request(text: str | None, *, has_attachments: bool = False) -> bool:
    return route(text, has_attachments=has_attachments) is Route.REFLECTION


def is_skill_builder_request(text: str | None, *, has_attachments: bool = False) -> bool:
    return route(text, has_attachments=has_attachments) is Route.SKILL_BUILDER


def is_research_request(text: str | None, *, has_attachments: bool = False) -> bool:
    return route(text, has_attachments=has_attachments) is Route.RESEARCH


# The chat side of a reflection run.


_KIND_LABELS: Final[dict[str, str]] = {
    "memory": "Memory",
    "best_practice": "Best practice",
    "preference": "Preference change",
    "skill_draft": "Skill draft",
}
BUSY_TEXT: Final = (
    "A reflection is already running. Wait for it to finish (see Reflection runs on the "
    "Learning page), then ask again."
)


def answer_text(summary: str, proposals: list[dict[str, Any]]) -> str:
    """The chat answer of a reflection: the agent's summary, then its proposals."""
    parts = [summary.strip()] if summary.strip() else []
    if proposals:
        lines = ["**Proposals waiting for your approval** (open the Learning page to review):"]
        for item in proposals:
            label = _KIND_LABELS.get(str(item.get("kind")), "Proposal")
            title = " ".join(str(item.get("title") or "").split())
            lines.append(f"- {label}: {title}")
        parts.append("\n".join(lines))
    elif not parts:
        parts.append("The reflection filed no proposals.")
    return "\n\n".join(parts)


async def run_reflection_turn(
    deps: RunnerDeps,
    db: Session,
    turn: ActiveTurn,
    request: TurnRequest,
    message_id: str,
    emit: Emit,
    outcome: persistence.TurnOutcome | None = None,
) -> persistence.TurnOutcome:
    """Run the Reflection agent for a chat message and store its answer.

    The chat sees ``start``, ``delta``, ``tool_start``/``tool_end`` and one
    ``proposal`` event per filed proposal, then ``done`` (or ``error``). The
    assistant message keeps the summary and the proposal list, and its trace
    names the reflection run. ``outcome`` is the runner's live record: on a
    cancel the runner stores it, so it must already hold what was produced.
    """
    from app.services.learning.reflection_runs import (
        DELTA,
        DONE,
        ERROR,
        PROPOSAL,
        START,
        TOOL_END,
        TOOL_START,
        ReflectionBusyError,
        ReflectionDeps,
        ReflectionRequest,
        ReflectionRunService,
    )

    started = time.perf_counter()
    if outcome is None:
        outcome = persistence.TurnOutcome(status="error")
    outcome.context_trace = {"route": Route.REFLECTION.value}
    service = ReflectionRunService(
        ReflectionDeps(
            session_factory=deps.session_factory,
            llm_service=deps.llm_service,
            clock=deps.clock,
        )
    )
    run_request = ReflectionRequest(
        user_id=request.user_id, trigger="chat", text=request.text, message_id=message_id
    )
    try:
        active = service.begin(run_request)
    except ReflectionBusyError:
        outcome.error = {"code": "busy", "text": BUSY_TEXT}
        outcome.latency_ms = _ms(started)
        persistence.finish_turn(db, message_id, outcome)
        await emit(sse.ERROR, {**outcome.error, "message_id": message_id})
        return outcome
    # The chat's Stop button stops the run: they share one stop flag, and
    # the chat's backstop cancel reaches the run through this task.
    active.stop = turn.stop
    active.task = asyncio.current_task()
    outcome.context_trace["reflection_run_id"] = active.run_id
    final: dict[str, Any] = {}
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    filed: list[dict[str, Any]] = []

    async def relay(event: str, data: dict[str, Any]) -> None:
        if event == START:
            model = data.get("model") or {}
            outcome.provider, outcome.slug = model.get("provider"), model.get("slug")
            await emit(
                sse.START,
                {
                    "message_id": message_id,
                    "route": Route.REFLECTION.value,
                    "run_id": active.run_id,
                },
            )
        elif event == DELTA:
            texts.append(str(data.get("text") or ""))
            await emit(sse.DELTA, data)
        elif event == TOOL_START:
            await emit(sse.TOOL_START, data)
        elif event == TOOL_END:
            tool_calls.append(
                {k: data.get(k) for k in ("call_id", "name", "ok", "summary")} | {"result_id": None}
            )
            await emit(sse.TOOL_END, {**data, "result_id": None})
        elif event == PROPOSAL:
            filed.append({k: data.get(k) for k in ("id", "kind", "title")})
            await emit(sse.PROPOSAL, data)
        elif event in (DONE, ERROR):
            final.update(data, event=event)

    try:
        result = await service.run(active, run_request, relay)
    except asyncio.CancelledError:
        # Stopped by the chat's backstop: the run stored itself, and the
        # runner's cancel path stores this answer from ``outcome``. The
        # proposals already filed exist on the Learning page, so the answer
        # lists them too.
        outcome.status = "stopped"
        outcome.content = answer_text("".join(texts), filed)
        outcome.tool_calls = tool_calls
        outcome.latency_ms = _ms(started)
        raise
    outcome.tool_calls = tool_calls
    outcome.usage = result.usage
    outcome.latency_ms = _ms(started)
    if result.status == "error":
        outcome.status = "error"
        outcome.error = result.error or {"code": sse.MODEL_ERROR, "text": "The reflection failed."}
        outcome.content = "".join(texts)
        persistence.finish_turn(db, message_id, outcome)
        await emit(sse.ERROR, {**outcome.error, "message_id": message_id})
        return outcome
    outcome.status = "stopped" if result.status == "stopped" else "complete"
    outcome.content = answer_text(result.summary, result.proposals)
    persistence.finish_turn(db, message_id, outcome)
    await emit(
        sse.DONE,
        {
            "message_id": message_id,
            "status": outcome.status,
            "usage": outcome.usage,
            "latency_ms": outcome.latency_ms,
            "confidence": None,
            "route": Route.REFLECTION.value,
            "run_id": active.run_id,
            "summary": result.summary,
            "proposals": result.proposals,
        },
    )
    return outcome


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


# The chat side of a Skill-builder run.


SKILL_BUSY_TEXT: Final = (
    "A skill-builder run is already running. Wait for it to finish (see the Skills page), "
    "then ask again."
)


def skill_answer_text(
    summary: str, drafts: list[dict[str, Any]], replays: list[dict[str, Any]]
) -> str:
    """The chat answer of a Skill-builder run: the agent's summary, then its drafts."""
    parts = [summary.strip()] if summary.strip() else []
    if drafts:
        rates: dict[Any, Any] = {}
        for item in replays:
            rates[item.get("skill_version_id")] = item.get("pass_rate")
        lines = [
            "**Skill drafts waiting for your review** (open the Skills page to test and approve):"
        ]
        for item in drafts:
            title = " ".join(str(item.get("title") or "").split())
            label = "Edit" if item.get("kind") == "edit" else "New skill"
            line = f"- {label}: {title} v{item.get('version')}"
            rate = rates.get(item.get("skill_version_id"))
            if isinstance(rate, int | float):
                line += f" (replay pass rate {round(rate * 100)}%)"
            lines.append(line)
        parts.append("\n".join(lines))
    elif not parts:
        parts.append("The skill builder drafted no skills.")
    return "\n\n".join(parts)


async def run_skill_builder_turn(
    deps: RunnerDeps,
    db: Session,
    turn: ActiveTurn,
    request: TurnRequest,
    message_id: str,
    emit: Emit,
    outcome: persistence.TurnOutcome | None = None,
) -> persistence.TurnOutcome:
    """Run the Skill-builder agent for a chat message and store its answer.

    The chat sees ``start``, ``delta``, ``tool_start``/``tool_end``, one
    ``draft`` event per drafted version and one ``replay`` event per replay,
    then ``done`` (or ``error``). The assistant message keeps the summary
    and the draft list, and its trace names the builder run.
    """
    from app.services.skills.builder_runs import (
        DELTA,
        DRAFT,
        REPLAY,
        START,
        TOOL_END,
        TOOL_START,
        BuilderDeps,
        BuilderRequest,
        SkillBuilderBusyError,
        SkillBuilderRunService,
    )

    started = time.perf_counter()
    if outcome is None:
        outcome = persistence.TurnOutcome(status="error")
    outcome.context_trace = {"route": Route.SKILL_BUILDER.value}
    service = SkillBuilderRunService(
        BuilderDeps(
            session_factory=deps.session_factory,
            llm_service=deps.llm_service,
            clock=deps.clock,
        )
    )
    run_request = BuilderRequest(user_id=request.user_id, trigger="chat", text=request.text)
    try:
        active = service.begin(run_request)
    except SkillBuilderBusyError:
        outcome.error = {"code": "busy", "text": SKILL_BUSY_TEXT}
        outcome.latency_ms = _ms(started)
        persistence.finish_turn(db, message_id, outcome)
        await emit(sse.ERROR, {**outcome.error, "message_id": message_id})
        return outcome
    # The chat's Stop button stops the run (one stop flag, one task).
    active.stop = turn.stop
    active.task = asyncio.current_task()
    outcome.context_trace["skill_builder_run_id"] = active.run_id
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    drafted: list[dict[str, Any]] = []
    replays: list[dict[str, Any]] = []

    async def relay(event: str, data: dict[str, Any]) -> None:
        if event == START:
            model = data.get("model") or {}
            outcome.provider, outcome.slug = model.get("provider"), model.get("slug")
            await emit(
                sse.START,
                {
                    "message_id": message_id,
                    "route": Route.SKILL_BUILDER.value,
                    "run_id": active.run_id,
                },
            )
        elif event == DELTA:
            texts.append(str(data.get("text") or ""))
            await emit(sse.DELTA, data)
        elif event == TOOL_START:
            await emit(sse.TOOL_START, data)
        elif event == TOOL_END:
            tool_calls.append(
                {k: data.get(k) for k in ("call_id", "name", "ok", "summary")} | {"result_id": None}
            )
            await emit(sse.TOOL_END, {**data, "result_id": None})
        elif event == DRAFT:
            drafted.append(dict(data))
            await emit(sse.SKILL_DRAFT, data)
        elif event == REPLAY:
            replays.append(dict(data))
            await emit(sse.SKILL_REPLAY, data)
        # DONE and ERROR are answered below from the run result.

    try:
        result = await service.run(active, run_request, relay)
    except asyncio.CancelledError:
        outcome.status = "stopped"
        outcome.content = skill_answer_text("".join(texts), drafted, replays)
        outcome.tool_calls = tool_calls
        outcome.latency_ms = _ms(started)
        raise
    outcome.tool_calls = tool_calls
    outcome.usage = result.usage
    outcome.latency_ms = _ms(started)
    if result.status == "error":
        outcome.status = "error"
        outcome.error = result.error or {
            "code": sse.MODEL_ERROR,
            "text": "The skill builder failed.",
        }
        outcome.content = "".join(texts)
        persistence.finish_turn(db, message_id, outcome)
        await emit(sse.ERROR, {**outcome.error, "message_id": message_id})
        return outcome
    outcome.status = "stopped" if result.status == "stopped" else "complete"
    outcome.content = skill_answer_text(result.summary, result.drafts, result.replays)
    persistence.finish_turn(db, message_id, outcome)
    await emit(
        sse.DONE,
        {
            "message_id": message_id,
            "status": outcome.status,
            "usage": outcome.usage,
            "latency_ms": outcome.latency_ms,
            "confidence": None,
            "route": Route.SKILL_BUILDER.value,
            "run_id": active.run_id,
            "summary": result.summary,
            "drafts": result.drafts,
            "replays": result.replays,
        },
    )
    return outcome
