"""The Analyst agent: tools, per-turn context, Agno wiring and the chat runner.

The agent reads market data and draws proposals on the chart. It never
places orders: app/agents/safety.py allow-lists every tool by name and
refuses anything that looks like an order, position, funds or account call.
"""
