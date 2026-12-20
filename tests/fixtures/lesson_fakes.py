"""Builders for lesson tests: a user, a chat with an agent answer, proposals, images.

Everything is written straight to the test database (no model, no
network): an assistant message carries the run id that the proposals'
``source.run_id`` names, which is how capture finds "what the agent did".
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import ChatMessage, ChatSession
from app.db.models.attachment import Attachment, ImageReading
from app.db.repositories import chat as chat_repo
from app.db.repositories import users as users_repo
from app.services.chart.annotation_service import AnnotationService
from app.services.chart.symbols import SymbolService
from tests.fixtures.indicator_fakes import FakeOhlcv, after_last, daily_bars

BARS = daily_bars(200)
ATR = 10.0


class FakeSymbols:
    async def symbol_info(self, *, symbol: str, exchange: str) -> dict[str, Any]:
        return {"symbol": symbol, "exchange": exchange, "tick_size": 0.05, "lot_size": 1}


class FakeIndicators:
    """A constant ATR on every bar, so delta_atr is easy to check."""

    async def compute_indicator(
        self,
        db: Any,
        symbol: str,
        exchange: str,
        timeframe: str,
        name: str,
        params: Any,
        from_ts: Any,
        to_ts: Any,
    ) -> dict[str, Any]:
        times = [b["time"] for b in BARS if from_ts - 30 * 86400 <= b["time"] <= to_ts]
        return {"time": times, "outputs": {"atr": [ATR] * len(times)}}


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def make_user(db: Session, name: str = "admin") -> int:
    user = users_repo.create(db, name, "not-a-real-hash")
    db.commit()
    return user.id


def service() -> AnnotationService:
    return AnnotationService(
        FakeOhlcv(BARS),
        symbols=SymbolService(FakeSymbols(), clock=lambda: after_last(BARS)),
        indicators=FakeIndicators(),
        clock=lambda: after_last(BARS),
    )


def make_session(db: Session, user_id: int, *, teach: bool = False) -> ChatSession:
    row = chat_repo.create_session(db, user_id, symbol="RELIANCE", exchange="NSE")
    row.teach_mode = teach
    db.commit()
    return row


def add_message(
    db: Session,
    session: ChatSession,
    role: str,
    content: str,
    *,
    run_id: str | None = None,
    created_at: datetime | None = None,
    chart_state_version: int | None = None,
) -> ChatMessage:
    when = created_at or utcnow()
    row = ChatMessage(
        id=str(uuid.uuid4()),
        session_id=session.id,
        seq=chat_repo.next_seq(db, session.id),
        role=role,
        status="complete",
        content=content,
        run_id=run_id,
        model_provider="chatgpt_plan" if role == "assistant" else None,
        model_slug="fake-vision-model" if role == "assistant" else None,
        chart_symbol="RELIANCE",
        chart_exchange="NSE",
        chart_timeframe="D",
        chart_state_version=chart_state_version,
        created_at=when,
        completed_at=when,
    )
    db.add(row)
    db.commit()
    return row


def hline(index: int = 150, semantic: str = "support", **extra: Any) -> dict[str, Any]:
    bar = BARS[index]
    return {
        "tool": "hline",
        "semantic": semantic,
        "points": [{"time": bar["time"], "price": bar["low"]}],
        **extra,
    }


def zone(first: int = 140, last: int = 150) -> dict[str, Any]:
    lows = [b["low"] for b in BARS[first : last + 1]]
    highs = [b["high"] for b in BARS[first : last + 1]]
    return {
        "tool": "zone",
        "semantic": "demand",
        "points": [
            {"time": BARS[first]["time"], "price": max(highs)},
            {"time": BARS[last]["time"], "price": min(lows)},
        ],
        "label": "Demand zone",
    }


def propose(
    db: Session,
    user_id: int,
    svc: AnnotationService,
    items: list[dict[str, Any]],
    *,
    run_id: str | None = "run-1",
) -> list[dict[str, Any]]:
    source = {"model": "chatgpt_plan/fake", "run_id": run_id, "evidence": []} if run_id else None
    result = run(svc.propose(db, user_id, "RELIANCE", "NSE", "D", items, source=source))
    assert result["rejected"] == [], result["rejected"]
    return list(result["created"])


def drag_price(
    db: Session, user_id: int, svc: AnnotationService, annotation: dict[str, Any], delta: float
) -> dict[str, Any]:
    points = [{"time": p["time"], "price": p["price"]} for p in annotation["points"]]
    points[0]["price"] = round(points[0]["price"] + delta, 2)
    return dict(run(svc.edit(db, user_id, annotation["id"], annotation["version"], points)))


def add_attachment(
    db: Session,
    user_id: int,
    message: ChatMessage | None,
    *,
    caption: str = "My marked chart",
) -> Attachment:
    digest = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
    row = Attachment(
        id=str(uuid.uuid4()),
        user_id=user_id,
        message_id=message.id if message is not None else None,
        path=f"2026/12/{digest[:8]}.png",
        thumbnail_path=f"2026/12/{digest[:8]}_thumb.png",
        llm_path=f"2026/12/{digest[:8]}_llm.png",
        mime="image/png",
        width=800,
        height=600,
        bytes=1234,
        sha256=digest,
        caption=caption,
        symbol="RELIANCE",
        exchange="NSE",
        timeframe="D",
        created_at=utcnow(),
        sent_at=utcnow() if message is not None else None,
    )
    db.add(row)
    db.commit()
    return row


def add_reading(
    db: Session, attachment: Attachment, message: ChatMessage | None = None
) -> ImageReading:
    row = ImageReading(
        attachment_id=attachment.id,
        message_id=message.id if message is not None else None,
        markings=[
            {
                "kind": "zone",
                "label": "Demand",
                "price_range_est": [990.0, 1005.0],
                "time_range_est": ["2023-07-03", "2023-07-14"],
                "confidence": "medium",
                "notes": "drawn from the base candle",
            }
        ],
        summary="A demand zone under the last swing low.",
        model="chatgpt_plan/fake-vision-model",
        created_at=utcnow(),
    )
    db.add(row)
    db.commit()
    return row


def age(row: Any, db: Session, seconds: float, *fields: str) -> None:
    """Move timestamps of ``row`` back by ``seconds`` (to test the windows)."""
    for name in fields or ("updated_at",):
        setattr(row, name, getattr(row, name) - timedelta(seconds=seconds))
    db.commit()
