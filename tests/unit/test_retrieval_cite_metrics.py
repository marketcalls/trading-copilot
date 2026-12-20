"""Citations of applied items in the brief, and the edit size kept in turn metrics."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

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


def _record(**extra: Any) -> dict[str, Any]:
    return {
        "memories": [
            {
                "id": "m1",
                "version": 3,
                "title": "Always uses the 20 and 50 period EMA on the daily chart to...",
                "label": "[M1]",
            }
        ],
        "best_practices": [
            {"id": "b1", "version": 2, "title": "Weekly balance zones", "label": "[B1]"},
            {"id": "b2", "version": 1, "title": "Trend", "label": "[B2]"},
        ],
        "skills": [],
        **extra,
    }


def _cited(out: dict[str, Any]) -> tuple[list[bool], list[bool]]:
    return [m["cited"] for m in out["memories"]], [b["cited"] for b in out["best_practices"]]


def test_labels_decide_what_is_cited() -> None:
    out = cite_applied(
        _record(), ["Best practice [B1] 'Weekly balance zones' v2", "Memory [M1] 'x'"]
    )
    assert _cited(out) == ([True], [True, False])


def test_full_memory_text_matches_a_truncated_title() -> None:
    full = "Always uses the 20 and 50 period EMA on the daily chart to judge the trend direction"
    assert _cited(cite_applied(_record(), [f"Memory '{full}'"])) == ([True], [False, False])
    middle = "Memory 'Always uses the 20 and 50 period EMA ... trend direction'"
    assert _cited(cite_applied(_record(), [middle]))[0] == [True]


def test_short_titles_do_not_match_other_citations() -> None:
    lines = [
        "Memory 'Always uses the 20 and 50 period EMA to judge the trend direction'",
        "Best practice 'Weekly balance zones' v2",
    ]
    # 'Trend' is a word in both lines but neither cites the best practice 'Trend'.
    assert _cited(cite_applied(_record(), lines))[1] == [True, False]


def test_another_version_is_not_a_citation() -> None:
    out = cite_applied(_record(), ["Best practice 'Weekly balance zones' v1"])
    assert _cited(out)[1] == [False, False]
    out = cite_applied(_record(), ["Best practice [B1] 'Weekly balance zones' v1"])
    assert _cited(out)[1] == [False, False]


def test_kind_must_match_without_a_label() -> None:
    out = cite_applied(_record(), ["Memory 'Weekly balance zones'"])
    assert _cited(out)[1] == [False, False]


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
