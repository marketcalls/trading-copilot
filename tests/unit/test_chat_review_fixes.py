"""Review regressions of the chat runtime that need no model: request size,
the startup sweep, shutdown, the visible range choice and the confidence words."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request

from app.agents import persistence
from app.agents.brief import normalise_confidence, parse_brief
from app.agents.context import choose_visible_range
from app.agents.runner import TurnRegistry
from app.api.routes import chat as chat_routes
from app.db.models import ChatMessage
from app.db.repositories import chat as chat_repo
from app.db.repositories import users as users_repo


def _request(headers: dict[str, str], body: bytes = b"{}") -> Request:
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    return Request(scope, receive)


def test_oversized_content_length_is_a_413_not_a_400() -> None:
    with pytest.raises(chat_routes.RequestError) as info:
        asyncio.run(chat_routes._read_body(_request({"content-length": "9000000"})))
    assert info.value.status_code == 413
    assert info.value.message == "request body is too large"


@pytest.mark.parametrize("value", ["abc", "-5", ""])
def test_malformed_content_length_is_a_400(value: str) -> None:
    with pytest.raises(chat_routes.RequestError) as info:
        asyncio.run(chat_routes._read_body(_request({"content-length": value})))
    assert info.value.status_code == 400


def test_normal_body_is_read() -> None:
    body = asyncio.run(chat_routes._read_body(_request({"content-length": "11"}, b'{"text":1}')))
    assert body == {"text": 1}


def _streaming_row(db: Session) -> str:
    user = users_repo.create(db, "admin", "not-a-real-hash")
    db.commit()
    session = chat_repo.create_session(db, user.id)
    rows = persistence.start_turn(
        db, session, "hi", symbol="RELIANCE", exchange="NSE", timeframe="D", image_attached=False
    )
    return rows.message_id


def test_startup_marks_leftover_streaming_answers_as_interrupted(
    db: Session, session_factory: sessionmaker[Session]
) -> None:
    message_id = _streaming_row(db)
    app = SimpleNamespace(state=SimpleNamespace(session_factory=session_factory))
    asyncio.run(chat_routes.on_startup(app))  # type: ignore[arg-type]
    with session_factory() as fresh:
        row = fresh.get(ChatMessage, message_id)
        assert row is not None
        assert row.status == "error" and row.error["code"] == "interrupted"
        assert row.completed_at is not None
    assert isinstance(app.state.chat_turns, TurnRegistry)
    # Nothing left to sweep the second time.
    with session_factory() as again:
        assert persistence.sweep_interrupted(again) == 0


def test_shutdown_waits_for_cancelled_turns_to_store_their_answer() -> None:
    stored: list[str] = []

    async def scenario() -> None:
        registry = TurnRegistry()
        turn = registry.begin("s1")

        async def run() -> None:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)  # the cancel handler writes the row
                stored.append("partial answer")

        turn.task = asyncio.create_task(run())
        await asyncio.sleep(0)
        app = SimpleNamespace(state=SimpleNamespace(chat_turns=registry))
        await chat_routes.on_shutdown(app)  # type: ignore[arg-type]

    asyncio.run(scenario())
    assert stored == ["partial answer"]


def test_live_visible_range_wins_and_a_foreign_saved_range_is_ignored() -> None:
    state = {"timeframe": "1h", "visible_range": {"from": 100, "to": 200}}
    assert choose_visible_range((500, 900), state, "D") == {
        "from": 500,
        "to": 900,
        "source": "browser",
    }
    # Saved for the 1h pane: not used for D.
    assert choose_visible_range(None, state, "D") is None
    assert choose_visible_range(None, state, "1h") == {"from": 100, "to": 200, "source": "saved"}
    assert choose_visible_range((9, 3), state, "1h") == {"from": 100, "to": 200, "source": "saved"}


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Confidence: moderate", "medium"),
        ("Confidence level: very high", "high"),
        ("**Confidence:** very low", "low"),
        ("Confidence - Medium", "medium"),
        ("My confidence is high", None),
    ],
)
def test_server_confidence_uses_the_chip_vocabulary(line: str, expected: str | None) -> None:
    parsed = parse_brief(f"## Facts\n- a [tr_1]\n## Interpretation\nUp.\n{line}\n", {"tr_1"})
    assert parsed.confidence == expected


def test_normalise_confidence() -> None:
    assert normalise_confidence("Very  High") == "high"
    assert normalise_confidence("moderate") == "medium"
    assert normalise_confidence("unsure") is None
