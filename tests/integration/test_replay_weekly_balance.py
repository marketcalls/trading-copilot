"""Replay on weekly lessons built from cached daily bars: the pass rate follows the touch count.

Three lessons keep range A (three touches per edge) and one rejects range B
(two touches per edge), see tests/fixtures/weekly_balance.py. Replay must
rebuild W from the cached D bars, judge each lesson by geometry and give
75% at two touches, 100% at three and 25% at five, the same on every run.
This is the data the Phase 8 browser end-to-end test builds its skill on.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.services.skills.replay import ReplaySubject, replay
from tests.fixtures import weekly_balance as wb
from tests.fixtures.replay_fixtures import Correction, make_lesson, make_user

TRIGGERS = {"timeframes": ["W"], "task_tags": ["balance_zone"]}


def seed_weekly_lessons(db: Session, user_id: int) -> list[str]:
    rows = wb.store(db)
    end = wb.last_day(rows) + wb.DAY  # the Saturday after the last week
    ids = []
    for n, weeks_back in enumerate((6, 3, 0)):
        as_of = end - weeks_back * 7 * wb.DAY
        ranges = wb.zones_at(db, as_of)
        proposal = wb.shifted(ranges.a, 6.0)
        correction = (
            Correction("accept", ranges.a) if n == 1 else Correction("edit", proposal, ranges.a)
        )
        ids.append(
            make_lesson(
                db,
                user_id,
                [correction],
                as_of=as_of,
                symbol=wb.SYMBOL,
                timeframe="W",
                title=f"Weekly balance {n + 1}",
                explanation="Three touches on each edge before it counts as balance.",
                created_index=n,
            )
        )
    as_of = end - wb.DAY
    ranges = wb.zones_at(db, as_of)
    ids.append(
        make_lesson(
            db,
            user_id,
            [Correction("reject", ranges.b)],
            as_of=as_of,
            symbol=wb.SYMBOL,
            timeframe="W",
            title="Only two touches",
            explanation="Only two touches per edge, so it is not balance yet.",
            created_index=9,
        )
    )
    return ids


@pytest.mark.parametrize(("touches", "rate"), [(2, 0.75), (3, 1.0), (5, 0.25)])
def test_pass_rate_follows_the_touch_count(db: Session, touches: int, rate: float) -> None:
    user_id = make_user(db)
    seed_weekly_lessons(db, user_id)
    subject = ReplaySubject(triggers=TRIGGERS, tool_params={"balance_min_touches": touches})
    first = replay(db, subject, user_id=user_id)
    assert first.lessons_matched == 4 and first.lessons_skipped == 0
    assert first.pass_rate == rate
    by_title: dict[str, Any] = {r.title: r for r in first.results}
    rejected = by_title["Only two touches"]
    # The rejection passes exactly when the skill does not draw range B.
    assert (rejected.status == "passed") is (touches >= 3)
    # Reproducible: the same inputs give the same fingerprint.
    assert replay(db, subject, user_id=user_id).fingerprint == first.fingerprint
