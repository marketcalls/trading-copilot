"""Deterministic retrieval: scope match, task tags, budget, ranking, determinism."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.services.learning import best_practices, retrieval
from app.services.learning import memory_store as memory_mod
from app.services.learning.memory_store import MemoryStore
from app.services.learning.preferences import apply_changes
from tests.fixtures.learning_fakes import memory_store


def _practice(
    db: Session,
    title: str,
    scope: dict[str, Any],
    rules: list[str] | None = None,
    body: str | None = None,
) -> str:
    row = best_practices.create(
        db,
        title=title,
        body=body or f"{title} body",
        rules=rules or [f"{title} rule."],
        scope=scope,
        evidence={"lessons": [], "count": 0, "important": False},
    )
    return row.id


@pytest.fixture
def store(tmp_path: Path) -> MemoryStore:
    return memory_store(tmp_path)


def _select(db: Session, store: MemoryStore | None = None, **kwargs: Any) -> retrieval.Applicable:
    args: dict[str, Any] = {
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "timeframe": ["D", "M", "W", "1h"],
        "task_tags": [],
        "budget": 2000,
    }
    args.update(kwargs)
    return retrieval.select_applicable(db, memory_store=store, **args)


def test_scope_match_filters_symbol_and_timeframe(db: Session, store: MemoryStore) -> None:
    global_id = _practice(db, "Global rule", {})
    reliance = _practice(db, "Reliance rule", {"symbols": ["RELIANCE"]})
    _practice(db, "TCS rule", {"symbols": ["TCS"]})
    weekly = _practice(db, "Weekly rule", {"timeframes": ["W"]})
    _practice(db, "Quarterly rule", {"timeframes": ["Q"]})
    memory_mod.add_memory(db, store, "Global habit of the user", [], None)
    memory_mod.add_memory(db, store, "Only for INFY charts", [], {"symbol": "INFY"})

    result = _select(db, store)
    ids = [b["id"] for b in result.best_practices]
    # Most specific first: symbol, then timeframe, then global.
    assert ids == [reliance, weekly, global_id]
    assert [m["text"] for m in result.memories] == ["Global habit of the user"]

    daily_only = _select(db, store, timeframe="D")
    assert weekly not in [b["id"] for b in daily_only.best_practices]


def test_task_tags_filter_only_specific_requests(db: Session) -> None:
    balance = _practice(db, "Balance rule", {"task_tags": ["balance_zone"]})
    trend = _practice(db, "Trend rule", {"task_tags": ["trend"]})

    tags = retrieval.infer_task_tags("Where is the balance zone on the weekly?")
    assert "balance_zone" in tags and "analysis" not in tags
    specific = _select(db, task_tags=tags)
    assert [b["id"] for b in specific.best_practices] == [balance]

    general = _select(db, task_tags=retrieval.infer_task_tags("Analyse this chart"))
    assert {b["id"] for b in general.best_practices} == {balance, trend}
    untagged = _select(db, task_tags=[])
    assert {b["id"] for b in untagged.best_practices} == {balance, trend}


def test_disabled_practices_never_apply_and_current_version_is_used(db: Session) -> None:
    practice = _practice(db, "Weekly balance zones", {})
    best_practices.edit(db, practice, rules=["Version two rule."])
    (item,) = _select(db).best_practices
    assert item["version"] == 2 and "Version two rule." in item["text"]
    best_practices.set_enabled(db, practice, False)
    assert _select(db).best_practices == []


def test_budget_shortens_large_items_and_skips_what_does_not_fit(db: Session) -> None:
    big = _practice(db, "Big", {"symbols": ["RELIANCE"]}, rules=["word " * 400])
    small = _practice(db, "Small", {})
    result = _select(db, budget=100)
    # The big one is never skipped for its size alone: it is cut to its share.
    assert [b["id"] for b in result.best_practices] == [big]
    assert result.best_practices[0]["shortened"] is True
    assert result.skipped == [{"kind": "best_practice", "id": small, "reason": "budget"}]
    assert result.tokens_used <= 100
    assert _select(db, budget=0).best_practices == []


def test_a_maximal_best_practice_is_still_applied(db: Session) -> None:
    """Finding: a valid 2000-char body with 10 x 300-char rules used to exceed the budget."""
    rules = [f"Rule {i}: " + "touches on both edges " * 13 for i in range(10)]
    big = _practice(db, "Weekly balance zones", {}, rules=rules, body="Context. " * 222)
    result = _select(db, budget=retrieval.DEFAULT_BUDGET)
    (item,) = result.best_practices
    assert item["id"] == big and item["shortened"] is True
    assert item["tokens"] <= retrieval.item_cap(retrieval.DEFAULT_BUDGET)
    assert "more rules)" in item["rendered"] and "- Rule 0:" in item["rendered"]
    assert retrieval.too_large("Weekly balance zones", "Context. " * 222, rules, {})
    assert not retrieval.too_large("Small", "Short.", ["One rule."], {})


def test_selection_is_deterministic(db: Session, store: MemoryStore) -> None:
    for i in range(5):
        _practice(db, f"Rule {i}", {})
        memory_mod.add_memory(db, store, f"Habit number {i}", [], None)
    first = _select(db, store)
    for _ in range(3):
        again = _select(db, store)
        assert [b["id"] for b in again.best_practices] == [b["id"] for b in first.best_practices]
        assert [m["id"] for m in again.memories] == [m["id"] for m in first.memories]


def test_applied_record_has_ids_and_versions(db: Session, store: MemoryStore) -> None:
    practice = _practice(db, "Weekly balance zones", {})
    memory = memory_mod.add_memory(db, store, "uses 20/50 EMA on daily", [], None)
    record = _select(db, store).applied_record()
    assert record["best_practices"] == [
        {"id": practice, "version": 1, "title": "Weekly balance zones", "label": "[B1]"}
    ]
    assert record["memories"][0]["label"] == "[M1]"
    assert record["memories"][0]["id"] == memory["id"]
    assert record["memories"][0]["version"] == memory["version"]
    assert record["skills"] == []
    assert "preferences" not in record  # defaults: nothing to cite

    apply_changes(db, {"pivot_left": 5})
    record = _select(db, store).applied_record()
    assert record["preferences"]["changed"] == ["pivot_left"]


def test_no_store_means_no_memories_and_empty_shape(db: Session) -> None:
    result = _select(db)
    assert result.empty
    assert result.applied_record() == {"memories": [], "best_practices": [], "skills": []}


# Acceptance fix D23: an "always on daily" memory applies to every daily analysis.


def test_a_timeframe_memory_applies_whatever_the_task_tags(db: Session, store: MemoryStore) -> None:
    memory_mod.add_memory(
        db,
        store,
        "Always wants both the 20-day and 50-day EMAs on daily charts.",
        ["indicators"],
        {"timeframes": ["D"], "task_tags": ["indicator", "trend"]},
    )
    memory_mod.add_memory(db, store, "Tag-only habit", [], {"task_tags": ["indicator"]})
    _practice(db, "Daily trend rule", {"timeframes": ["D"], "task_tags": ["trend"]})
    text = "What is the daily picture on SBIN? Give me the key levels."
    levels = retrieval.infer_task_tags("Give me the key levels on SBIN.")
    assert levels == ["support_resistance"]
    daily = _select(db, store, timeframe="D", task_tags=levels)
    assert [m["text"] for m in daily.memories] == [
        "Always wants both the 20-day and 50-day EMAs on daily charts."
    ]
    # A best practice for one task keeps the tag filter.
    assert daily.best_practices == []
    # Off its timeframe the memory still does not apply.
    weekly = _select(db, store, timeframe="W", task_tags=levels)
    assert weekly.memories == []
    # "picture" reads as a general request now.
    assert "analysis" in retrieval.infer_task_tags(text)


def test_general_words_include_picture_and_view() -> None:
    for text in ("Daily picture on SBIN", "Your view on TCS?", "Overall, where is it going?"):
        assert "analysis" in retrieval.infer_task_tags(text), text
