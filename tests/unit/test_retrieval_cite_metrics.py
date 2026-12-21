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


def _edit(before: float, after: float, bars: int | None, atr: float | None = 10.0) -> Any:
    """One human edit of a one-point drawing: price ``before`` to ``after``, ``bars`` moved."""
    return SimpleNamespace(
        before={"points": [{"time": 0, "price": before}]},
        after={"points": [{"time": 0, "price": after}]},
        diff={
            "points": [
                {
                    "delta_time_bars": bars,
                    "delta_price_pct": (after - before) / before * 100,
                    "delta_atr": (after - before) / atr if atr else None,
                    "atr": atr,
                }
            ]
        },
    )


def test_edit_size_is_the_net_move_from_proposal_to_final() -> None:
    """Review fix: there and back measures zero; two drags the same way add up."""
    there_and_back = [_edit(100, 100, 5), _edit(100, 100, -5)]
    assert _edit_size(there_and_back) == {"edits": 2, "bars": 0, "pct": 0.0, "atr": 0.0}  # type: ignore[arg-type]
    # Two +1 ATR drags (ATR 10 at proposal): the final drawing is 2 ATR away.
    two_drags = [_edit(100, 110, 1), _edit(110, 120, 1, atr=12.0)]
    assert _edit_size(two_drags) == {"edits": 2, "bars": 2, "pct": 20.0, "atr": 2.0}  # type: ignore[arg-type]
    # The drawing's current points win over the last edit's after.
    current = [{"time": 0, "price": 95.0}]
    assert _edit_size(two_drags, current)["atr"] == 0.5  # type: ignore[arg-type]


def test_edit_size_keeps_the_largest_point_and_tolerates_missing_parts() -> None:
    events = [
        SimpleNamespace(
            before={"points": [{"price": 100}, {"price": 200}]},
            after={"points": [{"price": 101}, {"price": 190}]},
            diff={
                "points": [
                    {"delta_time_bars": -2, "atr": 2.0},
                    {"delta_time_bars": 1, "atr": None},
                ]
            },
        ),
        SimpleNamespace(before=None, after=None, diff=None),  # a label-only edit
    ]
    out = _edit_size(events, [{"price": 101}, {"price": 190}])  # type: ignore[arg-type]
    assert out == {"edits": 2, "bars": 2, "pct": 5.0, "atr": 0.5}


def test_inline_labels_count_when_the_answer_has_no_applied_list() -> None:
    """Acceptance fix D9: a recall answer cites [M1], [B1] and [M2] inline."""
    applied = {
        "memories": [
            {"id": "m1", "title": "Both EMAs", "label": "[M1]"},
            {"id": "m2", "title": "Brief answers", "label": "[M2]"},
            {"id": "m3", "title": "RSI period", "label": "[M3]"},
        ],
        "best_practices": [{"id": "b1", "version": 1, "title": "Weekly zones", "label": "[B1]"}],
        "skills": [],
    }
    content = (
        "**Charts:** both EMAs for trend context [M1]; weekly zones use closes [b1].\n\n"
        "**Answers:** keep them brief [M2]."
    )
    out = cite_applied(applied, [], content)
    assert [m["cited"] for m in out["memories"]] == [True, True, False]
    assert out["best_practices"][0]["cited"] is True
    # With an Applied list, only the list counts: a label in passing is not enough.
    listed = cite_applied(applied, ["Memory [M2]"], content)
    assert [m["cited"] for m in listed["memories"]] == [False, True, False]
    assert listed["best_practices"][0]["cited"] is False
    # No content, no Applied list: nothing is cited.
    assert cite_applied(applied, [])["memories"][0]["cited"] is False
