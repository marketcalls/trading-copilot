"""The skill version lifecycle: drafts, new versions, test-gated approval, rollback, on/off.

Rules (the user's spec):

* nothing is active without approval: a skill is used by the Analyst only
  when it is enabled and ``current_version`` names an approved version;
* every change is a new version (v1, v2 ...); old versions stay, so an
  answer's ``applied`` record ("Skill 'Weekly balance zones' v3") always
  names text that still exists;
* approval needs at least one finished replay test run of that version.
  A low pass rate does not block approval (the user decides), but it is
  returned with the decision so the page shows it;
* approving a version supersedes the previous approved one; a rollback
  makes an earlier approved (now superseded) version current again;
* a reject keeps the version and its reason; it can no longer be approved.

Examples (lessons, lesson images, chart snapshots) are checked against the
acting user: a skill can only cite the user's own lessons and images.

Decisions run under one lock and commit; the approved version is also
exported to data/skills/<name>/ (best effort, never read back).
"""

from __future__ import annotations

import difflib
import logging
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import (
    Attachment,
    Lesson,
    LessonAttachment,
    Proposal,
    Skill,
    SkillExample,
    SkillTestRun,
    SkillVersion,
)
from app.services.learning import scope as scope_mod
from app.services.lessons.text import clean_text
from app.services.skills import markdown as md
from app.services.skills.model import (
    SkillExampleSpec,
    SkillSpec,
    SkillSpecError,
    clean_change_summary,
    parse_spec,
    spec_from_draft,
)

logger = logging.getLogger(__name__)

REASON_LIMIT: Final = 1000
# Below this pass rate the page warns before approval (it does not block).
# The one threshold: the API's low_pass_rate flag and the Skills pages use it.
LOW_PASS_RATE: Final = 0.6
OPEN_STATUSES: Final[frozenset[str]] = frozenset({"draft", "testing"})
FINISHED_TEST: Final = "finished"

_decide_lock = threading.Lock()


class SkillNotFoundError(LookupError):
    """No skill (or version, or proposal) with that id."""


class SkillStateError(RuntimeError):
    """The action does not fit the current state (approve a rejected version...)."""


# Reading.


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def get_skill(db: Session, skill_id: Any) -> Skill:
    row = db.get(Skill, str(skill_id)) if skill_id else None
    if row is None:
        raise SkillNotFoundError("skill not found")
    return row


def get_skill_by_name(db: Session, name: str) -> Skill | None:
    return db.scalar(select(Skill).where(Skill.name == name))


def get_version(db: Session, skill_id: Any, version: Any) -> SkillVersion:
    skill = get_skill(db, skill_id)
    if isinstance(version, bool) or not isinstance(version, int):
        raise SkillNotFoundError("skill version not found")
    row = db.scalar(
        select(SkillVersion).where(
            SkillVersion.skill_id == skill.id, SkillVersion.version == version
        )
    )
    if row is None:
        raise SkillNotFoundError("skill version not found")
    return row


def get_version_by_id(db: Session, version_id: int) -> SkillVersion:
    row = db.get(SkillVersion, version_id)
    if row is None:
        raise SkillNotFoundError("skill version not found")
    return row


def versions_of(db: Session, skill_id: str) -> list[SkillVersion]:
    return list(
        db.scalars(
            select(SkillVersion)
            .where(SkillVersion.skill_id == skill_id)
            .order_by(SkillVersion.version)
        )
    )


def current_version(db: Session, skill: Skill) -> SkillVersion | None:
    if skill.current_version is None:
        return None
    return db.scalar(
        select(SkillVersion).where(
            SkillVersion.skill_id == skill.id, SkillVersion.version == skill.current_version
        )
    )


def examples_of(db: Session, version_id: int) -> list[SkillExample]:
    return list(
        db.scalars(
            select(SkillExample)
            .where(SkillExample.skill_version_id == version_id)
            .order_by(SkillExample.id)
        )
    )


def spec_of(db: Session, row: SkillVersion) -> SkillSpec:
    """The stored version as a SkillSpec (re-validated, so a bad row cannot slip through)."""
    skill = db.get(Skill, row.skill_id)
    return parse_spec(
        {
            "name": skill.name if skill is not None else "",
            "title": row.title,
            "description": row.description,
            "triggers": row.triggers or {},
            "steps": row.steps or [],
            "tool_params": row.tool_params or {},
            "allowed_tools": row.allowed_tools or [],
            "examples": [
                {"kind": e.kind, "ref_id": e.ref_id, "caption": e.caption}
                for e in examples_of(db, row.id)
            ],
        }
    )


def test_runs_of(db: Session, version_id: int) -> list[SkillTestRun]:
    return list(
        db.scalars(
            select(SkillTestRun)
            .where(SkillTestRun.skill_version_id == version_id)
            .order_by(SkillTestRun.started_at.desc(), SkillTestRun.id)
        )
    )


def latest_finished_run(db: Session, version_id: int) -> SkillTestRun | None:
    return db.scalar(
        select(SkillTestRun)
        .where(
            SkillTestRun.skill_version_id == version_id,
            SkillTestRun.status == FINISHED_TEST,
        )
        .order_by(SkillTestRun.finished_at.desc(), SkillTestRun.started_at.desc())
        .limit(1)
    )


def test_run_dict(run: SkillTestRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "status": run.status,
        "lessons_total": run.lessons_total,
        "lessons_matched": run.lessons_matched,
        "lessons_passed": run.lessons_passed,
        "lessons_skipped": run.lessons_skipped,
        "pass_rate": run.pass_rate,
        "previous_pass_rate": run.previous_pass_rate,
        "baseline": replay_baseline(run),
        "lessons_evaluated": max(0, (run.lessons_matched or 0) - (run.lessons_skipped or 0)),
        # No rate (no lesson could be checked) warns like a low one: the
        # replay vouches for nothing.
        "low_pass_rate": run.status == FINISHED_TEST
        and (run.pass_rate is None or run.pass_rate < LOW_PASS_RATE),
        "tolerance": run.tolerance,
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
    }


def replay_baseline(run: SkillTestRun) -> dict[str, Any] | None:
    from app.services.skills.replay import baseline_of

    return baseline_of(run)


def version_dict(db: Session, row: SkillVersion, *, results: bool = False) -> dict[str, Any]:
    latest = latest_finished_run(db, row.id)
    out: dict[str, Any] = {
        "id": row.id,
        "skill_id": row.skill_id,
        "version": row.version,
        "status": row.status,
        "title": row.title,
        "description": row.description,
        "triggers": row.triggers or {},
        "steps": list(row.steps or []),
        "tool_params": dict(row.tool_params or {}),
        "allowed_tools": list(row.allowed_tools or []),
        "body_markdown": row.body_markdown,
        "source": row.source,
        "source_proposal_id": row.source_proposal_id,
        "builder_run_id": row.builder_run_id,
        "model": {"provider": row.model_provider, "slug": row.model_slug},
        "change_summary": row.change_summary,
        "created_at": _iso(row.created_at),
        "decided_at": _iso(row.decided_at),
        "decision_reason": row.decision_reason,
        "examples": [
            {"kind": e.kind, "ref_id": e.ref_id, "caption": e.caption}
            for e in examples_of(db, row.id)
        ],
        "latest_test": test_run_dict(latest) if latest is not None else None,
        "can_approve": row.status in OPEN_STATUSES and latest is not None,
    }
    if results:
        out["test_runs"] = [
            {**test_run_dict(r), "results": r.results or []} for r in test_runs_of(db, row.id)
        ]
    return out


def _persona_name(db: Session, persona_id: str | None) -> str | None:
    """The name of the persona a skill is scoped to, for display (the id is not readable)."""
    if not persona_id:
        return None
    from app.db.models.persona import Persona

    row = db.get(Persona, persona_id)
    return row.name if row is not None else None


def to_dict(db: Session, skill: Skill, *, versions: bool = False) -> dict[str, Any]:
    rows = versions_of(db, skill.id)
    current = next((r for r in rows if r.version == skill.current_version), None)
    out: dict[str, Any] = {
        "id": skill.id,
        "name": skill.name,
        "title": skill.title,
        "enabled": skill.enabled,
        "current_version": skill.current_version,
        "active": bool(skill.enabled and current is not None and current.status == "approved"),
        "persona_scope": skill.persona_scope,
        "persona_scope_name": _persona_name(db, skill.persona_scope),
        "latest_version": rows[-1].version if rows else None,
        "pending_versions": [r.version for r in rows if r.status in OPEN_STATUSES],
        "created_at": _iso(skill.created_at),
        "updated_at": _iso(skill.updated_at),
        "current": version_dict(db, current) if current is not None else None,
    }
    if versions:
        out["versions"] = [version_dict(db, r, results=True) for r in rows]
    return out


def list_skills(db: Session, *, enabled_only: bool = False) -> list[dict[str, Any]]:
    query = select(Skill).order_by(Skill.updated_at.desc(), Skill.id)
    if enabled_only:
        query = query.where(Skill.enabled.is_(True))
    return [to_dict(db, row) for row in db.scalars(query)]


def get(db: Session, skill_id: Any) -> dict[str, Any]:
    return to_dict(db, get_skill(db, skill_id), versions=True)


# Examples.


def _owned_lesson(db: Session, user_id: int | None, lesson_id: str) -> Lesson:
    lesson = db.get(Lesson, lesson_id)
    if lesson is None or (user_id is not None and lesson.user_id != user_id):
        # One message for "missing" and "someone else's": no id probing.
        raise SkillSpecError(f"example lesson {lesson_id} does not exist")
    return lesson


def check_examples(
    db: Session, examples: Sequence[SkillExampleSpec], user_id: int | None
) -> list[SkillExampleSpec]:
    """The examples, each pointing at the user's own lesson or image; raises SkillSpecError.

    ``user_id`` None (an internal caller with no acting user) still checks
    that each row exists.
    """
    for example in examples:
        if example.kind in ("lesson", "chart_snapshot"):
            lesson = _owned_lesson(db, user_id, example.ref_id)
            if example.kind == "chart_snapshot" and not lesson.chart_state:
                raise SkillSpecError(f"lesson {example.ref_id} has no chart snapshot")
        else:
            image = db.get(Attachment, example.ref_id)
            if image is None or (user_id is not None and image.user_id != user_id):
                raise SkillSpecError(f"example image {example.ref_id} does not exist")
            in_lesson = image.lesson_id is not None or db.scalar(
                select(LessonAttachment.id).where(LessonAttachment.attachment_id == image.id)
            )
            if not in_lesson:
                raise SkillSpecError(
                    f"example image {example.ref_id} is not part of a lesson; only lesson "
                    "images can be skill examples"
                )
    return list(examples)


def example_texts(db: Session, row: SkillVersion) -> list[md.ExampleText]:
    """The version's examples as text for references/examples.md (no file paths, no bytes)."""
    out: list[md.ExampleText] = []
    for example in examples_of(db, row.id):
        item = md.ExampleText(kind=example.kind, ref_id=example.ref_id, caption=example.caption)
        if example.kind in ("lesson", "chart_snapshot"):
            lesson = db.get(Lesson, example.ref_id)
            if lesson is None:
                item.lines.append("(the lesson was deleted)")
            else:
                where = " ".join(v for v in (lesson.symbol, lesson.exchange, lesson.timeframe) if v)
                title = clean_text(lesson.title, 200)
                item.lines.append(f"Lesson: {title} ({where or 'no chart'})")
                if lesson.explanation:
                    item.lines.append(f"Explanation: {clean_text(lesson.explanation, 600)}")
                if example.kind == "chart_snapshot":
                    state = lesson.chart_state if isinstance(lesson.chart_state, Mapping) else {}
                    count = len(state.get("annotations") or [])
                    item.lines.append(
                        f"Chart snapshot: {state.get('symbol')} {state.get('timeframe')}, "
                        f"{count} drawings, as of {state.get('as_of') or 'capture time'}"
                    )
        else:
            image = db.get(Attachment, example.ref_id)
            if image is None:
                item.lines.append("(the image was deleted)")
            else:
                where = " ".join(v for v in (image.symbol, image.exchange, image.timeframe) if v)
                item.lines.append(f"Image: {where or 'no chart link'}")
                if image.caption:
                    item.lines.append(f"Image caption: {clean_text(image.caption, 300)}")
        out.append(item)
    return out


# Writing.


def _reason(value: Any) -> str | None:
    text = clean_text(value, REASON_LIMIT) if isinstance(value, str) else ""
    return text or None


def _add_version(
    db: Session,
    skill: Skill,
    spec: SkillSpec,
    *,
    number: int,
    source: str,
    source_proposal_id: str | None,
    builder_run_id: str | None,
    model_provider: str | None,
    model_slug: str | None,
    change_summary: str | None,
) -> SkillVersion:
    row = SkillVersion(
        skill_id=skill.id,
        version=number,
        status="draft",
        title=spec.title,
        description=spec.description,
        triggers=spec.triggers.model_dump(mode="json"),
        steps=list(spec.steps),
        tool_params=dict(spec.tool_params),
        allowed_tools=list(spec.allowed_tools),
        body_markdown=md.render_body(spec, number),
        source=source,
        source_proposal_id=source_proposal_id,
        builder_run_id=builder_run_id,
        model_provider=model_provider,
        model_slug=model_slug,
        change_summary=clean_change_summary(change_summary),
        created_at=utcnow(),
    )
    db.add(row)
    db.flush()
    for example in spec.examples:
        db.add(
            SkillExample(
                skill_version_id=row.id,
                kind=example.kind,
                ref_id=example.ref_id,
                caption=example.caption,
                created_at=utcnow(),
            )
        )
    skill.updated_at = utcnow()
    return row


def _source(value: str) -> str:
    if value not in ("agent", "import", "user_edit"):
        raise SkillSpecError("source must be agent, import or user_edit")
    return value


def create_draft(
    db: Session,
    raw: Any,
    *,
    user_id: int | None,
    source: str = "agent",
    source_proposal_id: str | None = None,
    builder_run_id: str | None = None,
    model_provider: str | None = None,
    model_slug: str | None = None,
    change_summary: str | None = None,
    persona_scope: str | None = None,
    commit: bool = True,
) -> SkillVersion:
    """A new skill with its v1 draft (inactive until tested and approved).

    Raises SkillSpecError for an invalid spec and SkillStateError when a
    skill with that name exists (propose a new version of it instead).
    """
    spec = raw if isinstance(raw, SkillSpec) else parse_spec(raw)
    check_examples(db, spec.examples, user_id)
    if get_skill_by_name(db, spec.name) is not None:
        raise SkillStateError(
            f"a skill named {spec.name} already exists; propose a new version of it instead"
        )
    now = utcnow()
    skill = Skill(
        id=str(uuid.uuid4()),
        name=spec.name,
        title=spec.title,
        enabled=True,
        current_version=None,
        persona_scope=persona_scope,
        created_at=now,
        updated_at=now,
    )
    db.add(skill)
    db.flush()
    row = _add_version(
        db,
        skill,
        spec,
        number=1,
        source=_source(source),
        source_proposal_id=source_proposal_id,
        builder_run_id=builder_run_id,
        model_provider=model_provider,
        model_slug=model_slug,
        change_summary=change_summary,
    )
    if commit:
        db.commit()
    return row


def new_version(
    db: Session,
    skill_id: Any,
    raw: Any,
    *,
    user_id: int | None,
    change_summary: str | None = None,
    source: str = "agent",
    source_proposal_id: str | None = None,
    builder_run_id: str | None = None,
    model_provider: str | None = None,
    model_slug: str | None = None,
    commit: bool = True,
) -> SkillVersion:
    """A new draft version of an existing skill (the current approved one stays live).

    The name is the skill's and cannot change (it is the export folder), so
    a spec without a name gets it and a spec with another name is refused.
    """
    skill = get_skill(db, skill_id)
    data = raw.content() if isinstance(raw, SkillSpec) else dict(raw or {})
    if not data.get("name"):
        data["name"] = skill.name
    if data["name"] != skill.name:
        raise SkillSpecError("a new version cannot rename the skill")
    spec = parse_spec(data)
    check_examples(db, spec.examples, user_id)
    last = db.scalar(
        select(func.max(SkillVersion.version)).where(SkillVersion.skill_id == skill.id)
    )
    row = _add_version(
        db,
        skill,
        spec,
        number=int(last or 0) + 1,
        source=_source(source),
        source_proposal_id=source_proposal_id,
        builder_run_id=builder_run_id,
        model_provider=model_provider,
        model_slug=model_slug,
        change_summary=change_summary,
    )
    if builder_run_id:
        _close_replaced_drafts(db, skill, row)
    if commit:
        db.commit()
    return row


def _close_replaced_drafts(db: Session, skill: Skill, row: SkillVersion) -> None:
    """Reject the open drafts of ``skill`` that the same builder run has now replaced.

    When the builder tunes a draft (v1, then v2 with other parameters) the
    earlier one is an intermediate step, not a proposal: left open it would
    wait for review next to its replacement, and approving it later would
    make a worse, older draft current over a newer approved one.
    """
    stale = db.scalars(
        select(SkillVersion).where(
            SkillVersion.skill_id == skill.id,
            SkillVersion.builder_run_id == row.builder_run_id,
            SkillVersion.id != row.id,
            SkillVersion.status.in_(sorted(OPEN_STATUSES)),
        )
    ).all()
    now = utcnow()
    for old in stale:
        old.status = "rejected"
        old.decided_at = now
        old.decision_reason = f"replaced by v{row.version} in the same builder run"


def mark_testing(db: Session, row: SkillVersion, *, commit: bool = False) -> SkillVersion:
    """Draft -> testing when a replay starts (other states are left alone)."""
    if row.status == "draft":
        row.status = "testing"
        if commit:
            db.commit()
    return row


def _export(db: Session, skill: Skill, data_dir: Path | None) -> None:
    """Write the current approved version to data/skills/<name>/ (never read back)."""
    if data_dir is None:
        return
    try:
        files = bundle(db, skill)
        md.write_to_disk(data_dir, skill.name, files)
    except Exception:
        # The export is a convenience copy: a failure must not undo a decision.
        logger.exception("Skill %s could not be exported to disk", skill.name)


def approve(
    db: Session,
    skill_id: Any,
    version: int,
    *,
    reason: Any = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Approve a tested draft and make it current. Commits.

    Returns the version dict with its latest test (pass rate, previous pass
    rate, ``low_pass_rate``) so the page can show what was approved.
    """
    with _decide_lock:
        row = get_version(db, skill_id, version)
        db.refresh(row)
        if row.status not in OPEN_STATUSES:
            raise SkillStateError(f"version {row.version} is {row.status} and cannot be approved")
        if latest_finished_run(db, row.id) is None:
            raise SkillStateError(
                "run a replay test of this version first: approval needs a finished test run"
            )
        skill = get_skill(db, row.skill_id)
        spec = spec_of(db, row)  # re-validate: a row that no longer validates is never activated
        try:
            # The approved version is exported as SKILL.md: one that would not pass
            # Agno's parser (or would read back differently) is never activated.
            md.render_skill_md(spec, row.version)
        except md.SkillBundleError as exc:
            raise SkillStateError(str(exc)) from None
        previous = current_version(db, skill)
        if previous is not None and previous.id != row.id and previous.status == "approved":
            previous.status = "superseded"
        now = utcnow()
        row.status = "approved"
        row.decided_at = now
        row.decision_reason = _reason(reason)
        skill.current_version = row.version
        skill.title = row.title
        skill.updated_at = now
        db.commit()
    _export(db, skill, data_dir)
    return version_dict(db, row)


def reject(db: Session, skill_id: Any, version: int, reason: Any = None) -> dict[str, Any]:
    """Reject a draft (kept with its reason; it can no longer be approved). Commits."""
    with _decide_lock:
        row = get_version(db, skill_id, version)
        db.refresh(row)
        if row.status not in OPEN_STATUSES:
            raise SkillStateError(f"version {row.version} is {row.status} and cannot be rejected")
        row.status = "rejected"
        row.decided_at = utcnow()
        row.decision_reason = _reason(reason)
        db.commit()
    return version_dict(db, row)


def rollback(
    db: Session, skill_id: Any, version: int, *, data_dir: Path | None = None
) -> dict[str, Any]:
    """Make an earlier approved (superseded) version current again. Commits."""
    with _decide_lock:
        skill = get_skill(db, skill_id)
        db.refresh(skill)
        target = get_version(db, skill.id, version)
        if target.version == skill.current_version:
            raise SkillStateError(f"v{target.version} is already the current version")
        if target.status != "superseded":
            raise SkillStateError(
                f"v{target.version} was never approved; only an earlier approved version "
                "can be rolled back to"
            )
        current = current_version(db, skill)
        if current is not None and current.status == "approved":
            current.status = "superseded"
        now = utcnow()
        target.status = "approved"
        target.decided_at = now
        target.decision_reason = (
            f"rolled back from v{skill.current_version}" if skill.current_version else None
        )
        skill.current_version = target.version
        skill.title = target.title
        skill.updated_at = now
        db.commit()
    _export(db, skill, data_dir)
    return to_dict(db, skill)


def set_enabled(db: Session, skill_id: Any, enabled: bool) -> dict[str, Any]:
    """Switch a skill on or off (an unapproved skill stays inactive either way). Commits."""
    skill = get_skill(db, skill_id)
    skill.enabled = bool(enabled)
    skill.updated_at = utcnow()
    db.commit()
    return to_dict(db, skill)


# Diff.


def _param_changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "added": {k: after[k] for k in sorted(after) if k not in before},
        "removed": {k: before[k] for k in sorted(before) if k not in after},
        "changed": {
            k: {"before": before[k], "after": after[k]}
            for k in sorted(before)
            if k in after and before[k] != after[k]
        },
    }


def diff(db: Session, skill_id: Any, from_version: int, to_version: int) -> dict[str, Any]:
    """What changed between two versions: per field, tool params per key, and a unified diff."""
    old = get_version(db, skill_id, from_version)
    new = get_version(db, skill_id, to_version)
    fields: dict[str, Any] = {}
    for name in ("title", "description", "triggers", "steps", "allowed_tools"):
        before, after = getattr(old, name), getattr(new, name)
        if before != after:
            fields[name] = {"before": before, "after": after}
    old_examples = [(e.kind, e.ref_id) for e in examples_of(db, old.id)]
    new_examples = [(e.kind, e.ref_id) for e in examples_of(db, new.id)]
    if old_examples != new_examples:
        fields["examples"] = {
            "before": [{"kind": k, "ref_id": r} for k, r in old_examples],
            "after": [{"kind": k, "ref_id": r} for k, r in new_examples],
        }
    params = _param_changes(old.tool_params or {}, new.tool_params or {})
    unified = list(
        difflib.unified_diff(
            (old.body_markdown or "").splitlines(),
            (new.body_markdown or "").splitlines(),
            fromfile=f"v{old.version}",
            tofile=f"v{new.version}",
            lineterm="",
        )
    )
    return {
        "skill_id": old.skill_id,
        "from": old.version,
        "to": new.version,
        "fields": fields,
        "tool_params": params,
        "unified": unified,
        "changed": bool(fields or any(params.values())),
    }


# Export and import.


def bundle(db: Session, skill: Skill, version: int | None = None) -> dict[str, str]:
    """The SKILL.md bundle files of a version (default: the current one, else the latest)."""
    if version is None:
        row = current_version(db, skill)
        if row is None:
            rows = versions_of(db, skill.id)
            if not rows:
                raise SkillNotFoundError("skill version not found")
            row = rows[-1]
    else:
        row = get_version(db, skill.id, version)
    return md.bundle_files(spec_of(db, row), row.version, example_texts(db, row))


def _base_version(db: Session, skill: Skill, version: int | None) -> SkillVersion:
    """``version`` of ``skill`` when it exists, else the current one, else the latest."""
    if version is not None:
        row = db.scalar(
            select(SkillVersion).where(
                SkillVersion.skill_id == skill.id, SkillVersion.version == int(version)
            )
        )
        if row is not None:
            return row
    row = current_version(db, skill)
    if row is not None:
        return row
    rows = versions_of(db, skill.id)
    if not rows:
        raise SkillNotFoundError("skill version not found")
    return rows[-1]


def inherited_examples(
    db: Session, row: SkillVersion, user_id: int | None
) -> list[SkillExampleSpec]:
    """The examples of ``row`` that still point at the user's own lessons and images.

    A new version made from an earlier one (an import of an exported
    bundle, an edit in the app) keeps that version's lessons and images, so
    changing one parameter does not cut the skill off from its evidence. An
    example whose lesson or image is gone is left out.
    """
    out: list[SkillExampleSpec] = []
    for example in examples_of(db, row.id):
        spec = SkillExampleSpec(kind=example.kind, ref_id=example.ref_id, caption=example.caption)
        try:
            check_examples(db, [spec], user_id)
        except SkillSpecError:
            continue
        out.append(spec)
    return out


def import_bundle(db: Session, raw: bytes, *, user_id: int | None) -> SkillVersion:
    """A zip bundle as a draft: a new skill, or a new version of the skill with that name.

    Raises SkillBundleError (refused bundle) or SkillSpecError. The bundle's
    examples are not imported: lesson and image ids of another install mean
    nothing here. A new version of a skill already here instead keeps the
    examples of the version it was exported as (else the current or latest
    version), as far as they still exist.
    """
    bundle_data = md.read_bundle(raw)
    spec = md.parse_imported_spec(bundle_data)
    summary = "Imported from a SKILL.md bundle" + (
        f" (exported as v{bundle_data.version})" if bundle_data.version else ""
    )
    existing = get_skill_by_name(db, spec.name)
    if existing is not None:
        base = _base_version(db, existing, bundle_data.version)
        kept = spec.model_copy(update={"examples": inherited_examples(db, base, user_id)})
        return new_version(
            db, existing.id, kept, user_id=user_id, change_summary=summary, source="import"
        )
    return create_draft(db, spec, user_id=user_id, source="import", change_summary=summary)


EDITABLE_FIELDS: Final = ("tool_params", "steps", "description", "title", "allowed_tools")


def edit_version(
    db: Session,
    skill_id: Any,
    changes: Mapping[str, Any],
    *,
    user_id: int | None,
    from_version: int | None = None,
    change_summary: Any = None,
) -> SkillVersion:
    """A new draft version made in the app from an earlier one, with some fields changed. Commits.

    ``changes`` may set the tool parameters, steps, description, title and
    allowed tools (each replaces that field); the triggers and the name stay.
    The examples of the base version are kept. Like any version it is
    inactive until it is replay tested and approved.
    """
    skill = get_skill(db, skill_id)
    unknown = sorted(set(changes) - set(EDITABLE_FIELDS))
    if unknown:
        raise SkillSpecError(f"{unknown[0]} cannot be edited here")
    if not changes:
        raise SkillSpecError("change at least one of: " + ", ".join(EDITABLE_FIELDS))
    base = _base_version(db, skill, from_version)
    if from_version is not None and base.version != from_version:
        raise SkillNotFoundError("skill version not found")
    before = spec_of(db, base).content()
    data = {**before, **{key: changes[key] for key in EDITABLE_FIELDS if key in changes}}
    data["examples"] = [e.model_dump(mode="json") for e in inherited_examples(db, base, user_id)]
    spec = parse_spec(data)
    if all(spec.content()[key] == before[key] for key in EDITABLE_FIELDS):
        raise SkillSpecError(f"nothing changed from v{base.version}")
    summary = _reason(change_summary) or f"Edited in the app from v{base.version}"
    return new_version(
        db, skill.id, spec, user_id=user_id, change_summary=summary, source="user_edit"
    )


# Phase 7 proposals.


def from_proposal(db: Session, proposal_id: Any, *, user_id: int | None) -> SkillVersion:
    """Turn a skill_draft proposal into a skill draft (or a new version of that skill). Commits.

    The proposal may be pending (the click is the user's decision to keep
    it) or already kept; a rejected one, or one already turned into a
    skill, is refused. The proposal's scope becomes the triggers and its
    evidence lessons the examples; free-form draft parameters that are not
    analysis preferences are kept as a note in the steps.
    """
    from app.services.learning import proposals as proposals_mod

    # The one lock for proposal decisions, so a click here cannot race an approve.
    with proposals_mod._decide_lock:
        proposal = _usable_proposal(db, proposal_id)
        content = proposal.content if isinstance(proposal.content, Mapping) else {}
        raw = spec_from_draft(content, proposal.title)
        raw["triggers"] = scope_mod.stored_scope(proposal.scope)
        raw["examples"] = _evidence_examples(db, proposal, user_id)
        existing = get_skill_by_name(db, str(raw.get("name") or ""))
        kwargs: dict[str, Any] = {
            "user_id": user_id,
            "source": "agent",
            "source_proposal_id": proposal.id,
            "model_provider": proposal.model_provider,
            "model_slug": proposal.model_slug,
            "change_summary": f"From skill draft proposal '{proposal.title}'",
            "commit": False,
        }
        try:
            if existing is not None:
                row = new_version(db, existing.id, raw, **kwargs)
            else:
                row = create_draft(db, raw, **kwargs)
            _link_proposal(proposal, row)
            db.commit()
        except Exception:
            db.rollback()
            raise
        return row


def _usable_proposal(db: Session, proposal_id: Any) -> Proposal:
    """A skill_draft proposal that may still become a skill; raises otherwise.

    Pending (turning it into a skill is the decision to keep it) or already
    kept; a rejected one, or one already turned into a skill, is refused.
    """
    proposal = db.get(Proposal, str(proposal_id)) if proposal_id else None
    if proposal is None:
        raise SkillNotFoundError("proposal not found")
    db.refresh(proposal)
    if proposal.kind != "skill_draft":
        raise SkillStateError("only a skill draft proposal can become a skill")
    if proposal.status == "rejected":
        raise SkillStateError("this skill draft was rejected")
    if dict(proposal.result_ref or {}).get("skill_id"):
        raise SkillStateError("this skill draft is already a skill")
    return proposal


def _link_proposal(proposal: Proposal, row: SkillVersion) -> None:
    """Mark a skill_draft proposal as kept and turned into ``row`` (not committed).

    Without this the proposal stays pending: the builder lists it again and
    the Learning page keeps offering "Turn into skill draft", which would
    make a duplicate version of the same skill.
    """
    if proposal.status == "pending":
        proposal.status = "approved"
        proposal.decided_at = utcnow()
    ref = dict(proposal.result_ref or {})
    ref.update({"kept": True, "activated": False, "skill_id": row.skill_id, "version": row.version})
    proposal.result_ref = ref


def save_with_proposal(
    db: Session, proposal_id: Any, create: Callable[[], SkillVersion]
) -> SkillVersion:
    """Run ``create`` (a draft or new version built with ``commit=False``) and link the
    skill_draft proposal it came from, in one transaction under the proposal lock. Commits.

    The Skill-builder's draft_skill and propose_skill_edit use this when
    they name a source proposal, the same path as :func:`from_proposal`.
    """
    from app.services.learning import proposals as proposals_mod

    with proposals_mod._decide_lock:
        proposal = _usable_proposal(db, proposal_id)
        try:
            row = create()
            _link_proposal(proposal, row)
            db.commit()
        except Exception:
            db.rollback()
            raise
        return row


def _evidence_examples(
    db: Session, proposal: Proposal, user_id: int | None
) -> list[dict[str, Any]]:
    evidence = proposal.evidence if isinstance(proposal.evidence, Mapping) else {}
    out: list[dict[str, Any]] = []
    for item in evidence.get("lessons") or []:
        lesson_id = str(item.get("lesson_id") or "") if isinstance(item, Mapping) else ""
        lesson = db.get(Lesson, lesson_id) if lesson_id else None
        if lesson is None or (user_id is not None and lesson.user_id != user_id):
            continue
        out.append({"kind": "lesson", "ref_id": lesson.id, "caption": item.get("quote")})
        if len(out) >= 6:
            break
    return out
