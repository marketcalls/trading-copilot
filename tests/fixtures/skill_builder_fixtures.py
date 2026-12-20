"""A stub skill backend and an environment for the Skill-builder tools' tests.

The stub stands in for app/services/skills (service.py and replay.py), so
the tools' own validation, grounding and budgets are tested apart from the
services. Skill text here is made up.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.agents.tools.skill_builder_tools import SkillBuilderEnv
from tests.fixtures.reflection_fixtures import StubBackend

EXISTING_ID = "skill-existing"


def existing_skill() -> dict[str, Any]:
    version = {
        "id": 11,
        "version": 1,
        "status": "approved",
        "title": "Weekly balance zones",
        "description": "Find weekly balance zones the way the user marks them.",
        "triggers": {"timeframes": ["W"], "task_tags": ["balance_zone"]},
        "steps": ["Find balance zones on the weekly chart"],
        "tool_params": {"balance_min_touches": 2},
        "allowed_tools": ["detect_balance_zones"],
        "change_summary": None,
        "latest_test": {"pass_rate": 0.5},
    }
    return {
        "id": EXISTING_ID,
        "name": "weekly-balance-zones",
        "title": "Weekly balance zones",
        "enabled": True,
        "active": True,
        "current_version": 1,
        "latest_version": 1,
        "pending_versions": [],
        "current": version,
        "versions": [version],
    }


@dataclass
class StubSkills:
    """Records drafts and edits; replays answer scripted pass rates in order."""

    skills: list[dict[str, Any]] = field(default_factory=lambda: [existing_skill()])
    drafts: list[dict[str, Any]] = field(default_factory=list)
    replay_rates: list[float | None] = field(default_factory=lambda: [0.5, 0.75, 1.0])
    replayed: list[int] = field(default_factory=list)
    proposals: list[dict[str, Any]] = field(default_factory=list)
    next_version_id: int = 100

    def list_skills(self, db: Session) -> list[dict[str, Any]]:
        return list(self.skills)

    def get_skill(self, db: Session, skill_id: str) -> dict[str, Any]:
        for skill in self.skills:
            if skill["id"] == skill_id:
                return skill
        raise LookupError(skill_id)

    def skill_drafts(self, db: Session) -> list[dict[str, Any]]:
        return list(self.proposals)

    def _record(self, skill_id: str, version: int, spec: dict[str, Any], **prov: Any):
        self.next_version_id += 1
        entry = {
            "skill_id": skill_id,
            "version": version,
            "skill_version_id": self.next_version_id,
            "title": spec["title"],
            "spec": spec,
            "provenance": prov,
        }
        self.drafts.append(entry)
        return entry

    def create_draft(self, db: Session, spec: dict[str, Any], **provenance: Any) -> dict[str, Any]:
        return self._record(f"skill-{spec['name']}", 1, spec, **provenance)

    def new_version(
        self, db: Session, skill_id: str, spec: dict[str, Any], **provenance: Any
    ) -> dict[str, Any]:
        self.get_skill(db, skill_id)
        return self._record(skill_id, 2, spec, **provenance)

    def run_replay(
        self, db: Session, skill_version_id: int, *, user_id: int | None
    ) -> dict[str, Any]:
        self.replayed.append(skill_version_id)
        rate = self.replay_rates.pop(0) if self.replay_rates else 0.5
        return {
            "id": f"run-{len(self.replayed)}",
            "skill_version_id": skill_version_id,
            "status": "finished",
            "lessons_total": 4,
            "lessons_matched": 2,
            "lessons_passed": 1 if rate == 0.5 else 2,
            "lessons_skipped": 0,
            "pass_rate": rate,
            "previous_pass_rate": None,
            "trend": "unknown",
            "tolerance": {"price_atr": 0.5, "time_bars": 2},
            "results": [
                {
                    "lesson_id": "lesson-x",
                    "status": "failed",
                    "score": 0.8,
                    "details": [
                        {
                            "kind": "zone",
                            "outcome": "accepted",
                            "passed": False,
                            "reason": "closest candidate is outside the tolerance",
                            "closest": {
                                "components": [
                                    {
                                        "name": "high",
                                        "distance": 0.6,
                                        "unit": "atr",
                                        "tolerance": 0.5,
                                        "passed": False,
                                    }
                                ]
                            },
                        }
                    ],
                }
            ],
        }


def make_builder_env(
    db: Session, user_id: int, skills: StubSkills | None = None, **kwargs: Any
) -> SkillBuilderEnv:
    return SkillBuilderEnv(
        db=db,
        user_id=user_id,
        run_id="builder-run-1",
        backend=StubBackend(),
        skills=skills or StubSkills(),
        model_provider="chatgpt_plan",
        model_slug="plan-alpha",
        **kwargs,
    )


def balance_spec(**changes: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "name": "weekly-balance-three-touches",
        "title": "Weekly balance zones with three touches",
        "description": "Mark weekly balance zones only after three touches on both edges.",
        "triggers": {"timeframes": ["W"], "task_tags": ["balance_zone"], "phrases": ["balance"]},
        "steps": [
            "Run detect_balance_zones on the weekly chart",
            "Keep zones with at least three touches on both edges",
        ],
        "tool_params": {"balance_min_touches": 3},
        "allowed_tools": ["detect_balance_zones"],
    }
    spec.update(changes)
    return spec
