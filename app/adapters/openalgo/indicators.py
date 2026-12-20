"""The openalgo indicator library (``openalgo.ta``), and nothing else.

This and the gateway are the only modules that import the openalgo SDK.
``ta`` is a stateless ``TechnicalAnalysis`` singleton backed by a Rust
extension and numpy: it computes on arrays handed to it and never holds a
connection, an API key or a client. It cannot reach an order method, so it
does not need the gateway's allow-list; it is kept in its own module so the
safety scan can prove that this file imports the indicator library only
(tests/unit/test_gateway_safety.py).

The second import is the library's own anchor-period helper (pure numpy, no
I/O), which vwap and pivot_points use to decide where an anchor period
starts. Reusing it means the service's warm-up trimming for anchored
indicators splits periods exactly as the SDK does, rather than a copy that
could drift.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from openalgo.indicators import _anchors as _anchor_periods
from openalgo.indicators import ta as _ta


def library() -> Any:
    """The ``openalgo.ta`` singleton."""
    return _ta


def anchor_kind(anchor: str) -> tuple[str, int]:
    """(kind, size) of an anchor name: ("day", 1), ("months", 3), ("seconds", 3600), ...

    Raises ValueError for a name the SDK does not document.
    """
    kind, size = _anchor_periods.check_anchor(anchor)
    return str(kind), int(size)


def anchor_starts(times: Any, anchor: str) -> np.ndarray:
    """Boolean array, True on the first bar of every anchor period (bar 0 included)."""
    return np.asarray(_anchor_periods.anchor_starts(times, anchor), dtype=bool)
