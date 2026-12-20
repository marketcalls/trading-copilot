"""Citations of applied items in the brief, and the edit size kept in turn metrics."""

from __future__ import annotations

from types import SimpleNamespace

from app.agents.runner import cite_applied
from app.services.learning.metrics import _edit_size


def test_cite_applied_marks_items_the_brief_names() -> None:
    applied = {
        "memories": [{"id": "m1", "version": 5, "title": "uses 20/50 EMA on daily"}],
        "best_practices": [
            {"id": "b1", "version": 2, "title": "Weekly balance zones"},
            {"id": "b2", "version": 1, "title": "Trend lines"},
        ],
        "skills": [],
    }
    out = cite_applied(
        applied, ["Best practice 'Weekly balance zones' v2", "Memory 'uses 20/50 EMA on daily'"]
    )
    assert [b["cited"] for b in out["best_practices"]] == [True, False]
    assert out["memories"][0]["cited"] is True
    assert cite_applied({"memories": [], "best_practices": [], "skills": []}, []) == {
        "memories": [],
        "best_practices": [],
        "skills": [],
    }


def test_edit_size_sums_bars_and_keeps_largest_moves() -> None:
    events = [
        SimpleNamespace(
            diff={"points": [{"delta_time_bars": -2, "delta_price_pct": 0.5, "delta_atr": 0.3}]}
        ),
        SimpleNamespace(
            diff={"points": [{"delta_time_bars": 1, "delta_price_pct": -1.25, "delta_atr": None}]}
        ),
        SimpleNamespace(diff=None),
    ]
    assert _edit_size(events) == {"edits": 3, "bars": 3, "pct": 1.25, "atr": 0.3}  # type: ignore[arg-type]
