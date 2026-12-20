"""One task tag vocabulary for scopes and retrieval (review findings 10 and 18).

A scope tag the retrieval side can never infer would make an approved item
silently never apply; these tests pin that every accepted tag can match the
request it was written for.
"""

from __future__ import annotations

import pytest

from app.agents.tools.reflection_tools import ScopeIn
from app.services.learning import retrieval
from app.services.learning import scope as scope_mod


def _score(item_tags: list[str], text: str, timeframes: list[str] | None = None) -> int | None:
    tags = retrieval.infer_task_tags(text)
    specific = [t for t in tags if t != retrieval.GENERAL_TAG]
    scope = scope_mod.normalise_scope({"task_tags": item_tags, "timeframes": timeframes or []})
    return scope_mod.match_score(
        scope,
        symbol="RELIANCE",
        exchange="NSE",
        timeframes=["W", "D"],
        task_tags=specific,
        tags_filter=bool(specific) and retrieval.GENERAL_TAG not in tags,
    )


def test_retrieval_and_scopes_share_one_vocabulary() -> None:
    assert set(retrieval.TASK_KEYWORDS) == set(scope_mod.TASK_TAGS)
    description = ScopeIn.model_fields["task_tags"].description or ""
    for tag in scope_mod.TASK_TAGS:
        assert tag in description
    assert "swings" not in description


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("balance", "balance_zone"),
        ("Balance Zones", "balance_zone"),
        ("range", "balance_zone"),
        ("swings", "swing"),
        ("pivots", "swing"),
        ("zones", "zone"),
        ("trendlines", "trend"),
        ("support", "support_resistance"),
        ("top-down", "topdown"),
        ("ema", "indicator"),
    ],
)
def test_synonyms_map_to_the_vocabulary(raw: str, canonical: str) -> None:
    assert scope_mod.normalise_scope({"task_tags": [raw]})["task_tags"] == [canonical]


def test_unknown_tags_are_refused_with_the_allowed_list() -> None:
    with pytest.raises(scope_mod.ScopeError) as info:
        scope_mod.normalise_scope({"task_tags": ["fibonacci"]})
    message = str(info.value)
    assert "fibonacci" in message and "balance_zone" in message and "swing" in message


def test_rows_saved_earlier_are_read_leniently() -> None:
    scope = scope_mod.stored_scope({"task_tags": ["swings", "fibonacci"], "timeframes": ["W"]})
    # Synonyms are mapped; an unknown tag is kept, never widened to global.
    assert scope["task_tags"] == ["fibonacci", "swing"]
    assert scope["timeframes"] == ["W"]


@pytest.mark.parametrize(
    ("item_tags", "text"),
    [
        (["balance_zone"], "mark the zones on the weekly chart"),
        (["balance_zone"], "mark the demand zone"),
        (["balance"], "mark the balance zone"),
        (["swings"], "draw the swings"),
        (["zone"], "mark the balance zone on weekly"),
        (["pivots"], "Mark the swings on this chart"),
    ],
)
def test_items_apply_to_the_request_they_were_written_for(item_tags: list[str], text: str) -> None:
    assert _score(item_tags, text) is not None


def test_unrelated_tags_still_do_not_apply() -> None:
    assert _score(["balance_zone"], "draw the trend line") is None
    assert _score(["swing"], "mark the support level") is None


def test_scopes_overlap() -> None:
    week = scope_mod.normalise_scope({"timeframes": ["W"], "task_tags": ["balance_zone"]})
    day = scope_mod.normalise_scope({"timeframes": ["D"]})
    glob = scope_mod.empty_scope()
    zone = scope_mod.normalise_scope({"task_tags": ["zone"]})
    assert scope_mod.scopes_overlap(week, glob)
    assert not scope_mod.scopes_overlap(week, day)
    assert scope_mod.scopes_overlap(week, zone)
