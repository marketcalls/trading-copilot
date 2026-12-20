"""Research routing: multi-symbol and market-wide questions go to the Research agent.

The Analyst stays at the front: anything about the chart, one symbol's
structure, drawings, lessons or skills keeps going to it (or to the agent
it already went to). The tables below are the contract; a false positive
here costs the user the chart-aware Analyst, so the analyst table is long.
"""

from __future__ import annotations

import pytest

from app.agents import router
from app.agents.router import Route

RESEARCH = [
    "Compare RELIANCE, TCS and INFY",
    "compare reliance, tcs and infy over the last month",
    "Compare TCS with INFY",
    "compare HDFCBANK and ICICIBANK on the weekly",
    "TCS vs INFY",
    "RELIANCE versus ONGC: which is stronger?",
    "Which of TCS, INFY and WIPRO is outperforming?",
    "Which is stronger, TCS or INFY?",
    "which of these is the strongest: SBIN, PNB, BANKBARODA",
    "Rank RELIANCE, TCS, INFY and HDFCBANK by performance",
    "Show the relative strength of TCS against NIFTY",
    "relative strength of banks vs the index",
    "How are the sectors moving today?",
    "Which sectors are leading this week?",
    "What is the market breadth today?",
    "advance decline across my watchlist",
    "scan my watchlist for the strongest names",
    "When is the next expiry for NIFTY?",
    "List the expiry dates of BANKNIFTY options",
    "show NIFTY expiries",
    "Quotes for RELIANCE, TCS and INFY",
    "/research compare IT stocks",
    "/research",
]

ANALYST = [
    "Analyse this chart",
    "What is the trend on the weekly?",
    "Find balance zones on RELIANCE",
    "Draw the support and resistance levels",
    "Where are the swing highs and lows?",
    "Is RELIANCE in an uptrend?",
    "What does the RSI say?",
    "Compare the RSI with the MACD on this chart",
    "Compare the daily and the weekly trend",
    "compare this zone with the previous one",
    "Compare the last two swings",
    "Which timeframe is stronger, daily or weekly?",
    "Which of these zones is stronger?",
    "Which level is more important?",
    "Show me the volume profile",
    "Mark the breakout level",
    "Explain the top-down view",
    "What is the next resistance?",
    "Is this a good entry?",
    "Show me a table of the swings",
    "Give me a dashboard of the indicators",
    "price vs the 200 EMA",
    "close vs open of the last bar",
    "Compare the 20 and 50 EMA",
    "Rank the zones by strength",
    "sort the swings by size",
    "How strong is the trend relative to last month?",
    "What is the relative position of price in the range?",
    "Do not compare symbols, just analyse RELIANCE",
    "don't research, analyse the chart",
    "When does this candle expire?",
    "What happened at the last pivot?",
    "Teach me how you read balance zones",
    "Thanks, that helps",
    "",
]


@pytest.mark.parametrize("text", RESEARCH)
def test_research_questions_go_to_research(text: str) -> None:
    assert router.route(text) is Route.RESEARCH, text
    assert router.is_research_request(text)


@pytest.mark.parametrize("text", ANALYST)
def test_chart_questions_stay_with_the_analyst(text: str) -> None:
    assert router.route(text) is Route.ANALYST, text
    assert not router.is_research_request(text)


@pytest.mark.parametrize("text", ["Compare RELIANCE, TCS and INFY", "/research sectors"])
def test_attachments_keep_the_analyst_in_front(text: str) -> None:
    # An image is a chart question: only the Analyst can read it.
    assert router.route(text, has_attachments=True) is Route.ANALYST


def test_other_agents_win_over_research() -> None:
    assert router.route("/reflect") is Route.REFLECTION
    assert router.route("Reflect on what you learned") is Route.REFLECTION
    assert router.route("Build skills from recent learnings") is Route.SKILL_BUILDER


@pytest.mark.parametrize(
    "word,expected",
    [("RELIANCE", True), ("NSE:TCS", True), ("tcs", True), ("RSI", False), ("weekly", False)],
)
def test_instrument_words(word: str, expected: bool) -> None:
    assert router.is_instrument_word(word) is expected


# Review fixes: the app's own chart vocabulary is not a list of instruments.
CHART_VOCABULARY = [
    "compare B1 and B2",
    "compare [B1] and [B2]",
    "which is stronger, [B1] or [B2]?",
    "B1 vs B2 which holds",
    "M1 vs M2",
    "compare S1 and S2 levels",
    "R1 vs R2",
    "compare EMA20 and EMA50",
    "compare RSI14 and RSI21 on this chart",
    "long vs short",
    "bullish vs bearish",
    "bull vs bear case",
    "upside vs downside",
    "buy vs sell pressure",
    "is the hammer vs doji relevant",
    "spring vs upthrust",
    "is this an uptrend vs downtrend",
    "which is better, long or short here?",
    "breadth of this candle",
    "draw the zone. sector rotation aside, where is support?",
    "Show the bullish vs bearish case",
    "compare bull and bear scenarios",
    "Explain long vs short bias here",
    "compare buying and selling pressure",
    "compare bullish and bearish engulfing",
    "compare Monday and Friday",
    "daily or weekly, which is stronger?",
    "How strong is RELIANCE compared to last month?",
    "Is this zone stronger than the last one?",
    "Mark the zones and compare RELIANCE with TCS",
]

# Review fixes: common phrasings of a research request.
MORE_RESEARCH = [
    "How is RELIANCE doing compared to TCS?",
    "Is TCS outperforming INFY this month?",
    "Is TCS stronger than INFY?",
    "RELIANCE or TCS, which is stronger?",
    "compare the IT stocks TCS INFY WIPRO",
    "How is the market breadth across NIFTY stocks?",
]


@pytest.mark.parametrize("text", CHART_VOCABULARY)
def test_chart_vocabulary_is_not_a_research_request(text: str) -> None:
    assert router.route(text) is Route.ANALYST, text


@pytest.mark.parametrize("text", MORE_RESEARCH)
def test_more_research_phrasings_are_detected(text: str) -> None:
    assert router.route(text) is Route.RESEARCH, text


@pytest.mark.parametrize(
    "word", ["B1", "[B2]", "m3", "S1", "R2", "EMA20", "rsi14", "SMA200", "long", "doji"]
)
def test_labels_indicator_periods_and_dichotomies_are_not_instruments(word: str) -> None:
    assert router.is_instrument_word(word) is False


def test_teach_mode_keeps_notes_with_the_analyst() -> None:
    """A teaching note must reach the Analyst, which captures lessons."""
    assert router.route("TCS vs INFY: TCS holds better", teach=True) is Route.ANALYST
    assert router.route("Compare RELIANCE, TCS and INFY", teach=True) is Route.ANALYST
    # An explicit command still works, and the other agents are unaffected.
    assert router.route("/research sectors", teach=True) is Route.RESEARCH
    assert router.route("/reflect", teach=True) is Route.REFLECTION
    assert router.route("Compare RELIANCE, TCS and INFY") is Route.RESEARCH
