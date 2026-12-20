"""Deterministic market analysis tools for the Analyst agent.

Python does the arithmetic and the agent interprets it:

- prefs.py: the saved ``analysis_prefs`` every tool takes its parameters from;
- swings.py: pivot and zigzag swings with HH / HL / LH / LL labels;
- trend.py: trend state from swing structure, strength from ADX;
- balance.py: balance zones with touches and breakout direction;
- summary.py: a compact OHLCV summary of a window;
- topdown.py: trend per timeframe of the stack, alignment and conflicts;
- loader.py: bars via OhlcvService, ATR and ADX via IndicatorService;
- service.py: async facades returning JSON-safe dicts for the agent tools;
- models.py: result types with UTC epoch seconds and IST labels.

The pure modules (swings, trend, balance, summary) never touch the network
or the database, so they are tested on hand-built series.
"""
