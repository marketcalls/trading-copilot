"""Builders for skill tests: specs, finished replay runs, approved skills.

Everything is written straight to the test database (no model, no
network). A "finished test run" row stands in for the replay engine, which
has its own tests.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import SkillTestRun, SkillVersion
from app.services.skills import service


def spec(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": "weekly-balance-zones",
        "title": "Weekly balance zones",
        "description": "Mark balance zones on the weekly chart only after three touches.",
        "triggers": {"timeframes": ["W"], "task_tags": ["balance_zone"]},
        "steps": [
            "Call detect_balance_zones on the weekly timeframe.",
            "Keep only zones with three touches on both edges.",
            "Propose the zone with draw_annotations.",
        ],
        "tool_params": {"balance_min_touches": 3, "balance_min_bars": 6},
        "allowed_tools": ["detect_balance_zones", "draw_annotations"],
    }
    data.update(overrides)
    return data


def finish_run(
    db: Session,
    version: SkillVersion,
    *,
    pass_rate: float | None = 0.8,
    status: str = "finished",
    previous: float | None = None,
) -> SkillTestRun:
    now = utcnow()
    run = SkillTestRun(
        id=str(uuid.uuid4()),
        skill_version_id=version.id,
        status=status,
        lessons_total=5,
        lessons_matched=4,
        lessons_passed=3,
        lessons_skipped=1,
        pass_rate=pass_rate,
        previous_pass_rate=previous,
        tolerance={"atr": 0.5, "bars": 2},
        results=[],
        started_at=now,
        finished_at=now if status == "finished" else None,
    )
    db.add(run)
    db.commit()
    return run


def approved_skill(db: Session, user_id: int | None, **overrides: Any) -> SkillVersion:
    """A skill whose v1 is tested and approved (active when enabled)."""
    row = service.create_draft(db, spec(**overrides), user_id=user_id)
    finish_run(db, row)
    service.approve(db, row.skill_id, row.version)
    db.refresh(row)
    return row
