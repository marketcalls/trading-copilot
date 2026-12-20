"""The openalgo indicator library (``openalgo.ta``), and nothing else.

This and the gateway are the only modules that import the openalgo SDK.
``ta`` is a stateless ``TechnicalAnalysis`` singleton backed by a Rust
extension and numpy: it computes on arrays handed to it and never holds a
connection, an API key or a client. It cannot reach an order method, so it
does not need the gateway's allow-list; it is kept in its own module so the
safety scan can prove that this file imports the indicator library only
(tests/unit/test_gateway_safety.py).
"""

from __future__ import annotations

from typing import Any

from openalgo.indicators import ta as _ta


def library() -> Any:
    """The ``openalgo.ta`` singleton."""
    return _ta
