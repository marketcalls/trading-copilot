"""Approved memories through the real Agno MemoryManager on a temp SqliteDb."""

from __future__ import annotations

from pathlib import Path

import pytest
from agno.db.sqlite import SqliteDb
from agno.memory.manager import MemoryManager
from sqlalchemy.orm import Session

from app.agents.analyst import AGNO_USER_ID
from app.db.models import MemoryLink
from app.services.learning import memory_store as memory_mod
from app.services.learning.memory_store import (
    MemoryNotFoundError,
    MemoryStore,
    MemoryStoreError,
    MemoryValidationError,
)


@pytest.fixture
def agno(tmp_path: Path) -> SqliteDb:
    return SqliteDb(db_file=str(tmp_path / "agno.db"))


@pytest.fixture
def store(agno: SqliteDb) -> MemoryStore:
    return MemoryStore(agno)


def test_the_fixed_user_id_is_the_analysts(store: MemoryStore) -> None:
    assert store.user_id == AGNO_USER_ID != "default"


def test_add_list_replace_delete_round_trip(store: MemoryStore, agno: SqliteDb) -> None:
    added = store.add("Uses 20/50 EMA on the daily chart", ["Indicators", "ema"])
    assert added.memory == "Uses 20/50 EMA on the daily chart"
    assert added.topics == ["indicators", "ema"]
    # Stored under the fixed user id in Agno's own table.
    raw = MemoryManager(db=agno).get_user_memories(user_id=AGNO_USER_ID)
    assert [m.memory_id for m in raw or []] == [added.memory_id]
    assert MemoryManager(db=agno).get_user_memories(user_id="default") == []

    second = store.add("Prefers top-down from the monthly chart")
    assert {r.memory_id for r in store.list()} == {added.memory_id, second.memory_id}

    replaced = store.replace(added.memory_id, "Uses 10/20 EMA on the daily chart", ["ema"])
    assert replaced.memory_id == added.memory_id
    assert replaced.memory == "Uses 10/20 EMA on the daily chart"
    assert replaced.created_at == added.created_at
    assert store.get(added.memory_id).topics == ["ema"]

    store.delete(added.memory_id)
    assert store.get(added.memory_id) is None
    assert [r.memory_id for r in store.list()] == [second.memory_id]


def test_missing_memory_and_bad_input(store: MemoryStore) -> None:
    with pytest.raises(MemoryNotFoundError):
        store.replace("nope", "some text here")
    with pytest.raises(MemoryNotFoundError):
        store.delete("nope")
    with pytest.raises(MemoryValidationError):
        store.add("  ")
    with pytest.raises(MemoryValidationError):
        store.add("x" * 600)
    with pytest.raises(MemoryValidationError):
        store.add("valid text", ["<script>"])


def test_a_write_that_does_not_land_raises(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # MemoryManager swallows database errors; the store reads back and refuses.
    def broken(memory: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store.manager.db, "upsert_user_memory", broken)
    with pytest.raises(MemoryStoreError):
        store.add("Uses 20/50 EMA on the daily chart")


def test_link_functions_keep_scope_in_step(db: Session, store: MemoryStore) -> None:
    item = memory_mod.add_memory(db, store, "Marks zones on W first", ["zones"], {"timeframe": "W"})
    assert item["scope"]["timeframes"] == ["W"] and item["scope_label"] == "W"
    link = db.get(MemoryLink, item["id"])
    assert link is not None

    (listed,) = memory_mod.list_memories(db, store)
    assert listed["id"] == item["id"] and listed["scope"]["timeframes"] == ["W"]

    edited = memory_mod.update_memory(
        db,
        store,
        item["id"],
        memory="Marks zones on M and W first",
        scope={"timeframes": ["M", "W"]},
    )
    assert edited["memory"] == "Marks zones on M and W first"
    assert edited["scope"]["timeframes"] == ["M", "W"]
    assert edited["topics"] == ["zones"]

    memory_mod.delete_memory(db, store, item["id"])
    assert db.get(MemoryLink, item["id"]) is None
    assert memory_mod.list_memories(db, store) == []
    with pytest.raises(MemoryNotFoundError):
        memory_mod.get_memory(db, store, item["id"])


def test_store_for_session_uses_the_app_data_dir(db: Session) -> None:
    store = memory_mod.memory_store_for_session(db)
    assert store is not None
    record = store.add("Session-derived store works")
    assert memory_mod.memory_store_for_session(db).get(record.memory_id) is not None
