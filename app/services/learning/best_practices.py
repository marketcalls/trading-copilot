"""Best practices: scoped, versioned rule sets the Analyst applies when enabled.

A best practice is created only from an approved proposal (v1). Every later
edit on the Learning page adds a version (v2, v3 ...) and moves
``current_version``; old versions stay, so an answer's ``applied`` record
("Best practice 'Weekly balance zones' v2") always names text that still
exists. Evidence lessons carry over to the new version unless the edit
replaces them; example images are lesson attachments.

Each version row also keeps the title and scope it was saved with, so a
scope-only edit (which adds a version, because it changes where the rules
apply) is visible in the history, and "applied v1" can be traced to the
scope v1 had. A rename alone is not a version: it changes the live title.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import BestPractice, BestPracticeVersion, Proposal
from app.services.learning import content as content_mod
from app.services.learning import scope as scope_mod


class BestPracticeNotFoundError(LookupError):
    """No best practice (or version) with that id."""


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _row(db: Session, best_practice_id: Any) -> BestPractice:
    row = db.get(BestPractice, str(best_practice_id)) if best_practice_id else None
    if row is None:
        raise BestPracticeNotFoundError("best practice not found")
    return row


def current_version(db: Session, row: BestPractice) -> BestPracticeVersion:
    version = db.scalar(
        select(BestPracticeVersion).where(
            BestPracticeVersion.best_practice_id == row.id,
            BestPracticeVersion.version == row.current_version,
        )
    )
    if version is None:  # pragma: no cover - the two rows are written together
        raise BestPracticeNotFoundError("best practice version not found")
    return version


def version_dict(version: BestPracticeVersion) -> dict[str, Any]:
    scope = scope_mod.stored_scope(version.scope) if version.scope is not None else None
    return {
        "version": version.version,
        "title": version.title,
        "scope": scope,
        "scope_label": scope_mod.describe(scope) if scope is not None else None,
        "body": version.body,
        "rules": list(version.rules or []),
        "evidence": version.evidence or {"lessons": [], "count": 0, "important": False},
        "example_attachment_ids": list(version.example_attachment_ids or []),
        "created_from_proposal_id": version.created_from_proposal_id,
        "created_at": _iso(version.created_at),
    }


def to_dict(db: Session, row: BestPractice, *, versions: bool = False) -> dict[str, Any]:
    scope = scope_mod.stored_scope(row.scope)
    out = {
        "id": row.id,
        "title": row.title,
        "current_version": row.current_version,
        "enabled": row.enabled,
        "scope": scope,
        "scope_label": scope_mod.describe(scope),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "current": version_dict(current_version(db, row)),
    }
    if versions:
        rows = db.scalars(
            select(BestPracticeVersion)
            .where(BestPracticeVersion.best_practice_id == row.id)
            .order_by(BestPracticeVersion.version.desc())
        )
        out["versions"] = [version_dict(v) for v in rows]
    return out


def create(
    db: Session,
    *,
    title: str,
    body: str,
    rules: Sequence[str],
    scope: Mapping[str, Any] | None,
    evidence: Mapping[str, Any] | None,
    example_attachment_ids: Sequence[str] | None = None,
    proposal_id: str | None = None,
    commit: bool = True,
) -> BestPractice:
    """A new enabled best practice at v1 (inputs validated by the caller's content step)."""
    now = utcnow()
    row = BestPractice(
        id=str(uuid.uuid4()),
        title=content_mod.clean_title(title),
        current_version=1,
        enabled=True,
        scope=scope_mod.normalise_scope(scope),
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.add(
        BestPracticeVersion(
            best_practice_id=row.id,
            version=1,
            title=row.title,
            scope=row.scope,
            body=body,
            rules=list(rules),
            evidence=dict(evidence) if evidence else None,
            example_attachment_ids=list(example_attachment_ids or []),
            created_from_proposal_id=proposal_id,
            created_at=now,
        )
    )
    if commit:
        db.commit()
    else:
        db.flush()
    return row


def create_from_proposal(
    db: Session,
    proposal: Proposal,
    *,
    title: str,
    content: Mapping[str, Any],
    scope: Mapping[str, Any],
    commit: bool = True,
) -> BestPractice:
    """v1 from an approved best_practice proposal; examples default to the lessons' images."""
    examples = list(content.get("example_attachment_ids") or []) or content_mod.example_images(
        db, proposal.evidence or {}
    )
    return create(
        db,
        title=title,
        body=str(content["body"]),
        rules=list(content["rules"]),
        scope=scope,
        evidence=proposal.evidence,
        example_attachment_ids=examples,
        proposal_id=proposal.id,
        commit=commit,
    )


def edit(
    db: Session,
    best_practice_id: Any,
    *,
    title: str | None = None,
    body: str | None = None,
    rules: Sequence[str] | None = None,
    scope: Mapping[str, Any] | None = None,
    example_attachment_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Save an edit; a change to the text, rules, examples or scope adds a version. Commits.

    Scope is versioned too because it changes where the rules apply, which
    belongs in the audit trail; a rename alone only updates the title.
    """
    row = _row(db, best_practice_id)
    latest = current_version(db, row)
    new_title = content_mod.clean_title(title) if title is not None else row.title
    new_scope = scope_mod.normalise_scope(scope) if scope is not None else row.scope
    cleaned = content_mod.clean_content(
        db,
        "best_practice",
        {
            "body": body if body is not None else latest.body,
            "rules": list(rules) if rules is not None else list(latest.rules or []),
            "example_attachment_ids": (
                list(example_attachment_ids)
                if example_attachment_ids is not None
                else list(latest.example_attachment_ids or [])
            ),
        },
    )
    changed_text = (
        cleaned["body"] != latest.body
        or cleaned["rules"] != list(latest.rules or [])
        or cleaned["example_attachment_ids"] != list(latest.example_attachment_ids or [])
        or scope_mod.stored_scope(new_scope) != scope_mod.stored_scope(row.scope)
    )
    now = utcnow()
    if changed_text:
        row.current_version = latest.version + 1
        db.add(
            BestPracticeVersion(
                best_practice_id=row.id,
                version=row.current_version,
                title=new_title,
                scope=scope_mod.stored_scope(new_scope),
                body=cleaned["body"],
                rules=cleaned["rules"],
                evidence=latest.evidence,
                example_attachment_ids=cleaned["example_attachment_ids"],
                created_from_proposal_id=None,
                created_at=now,
            )
        )
    row.title = new_title
    row.scope = new_scope
    row.updated_at = now
    db.commit()
    return to_dict(db, row, versions=True)


def set_enabled(db: Session, best_practice_id: Any, enabled: bool) -> dict[str, Any]:
    row = _row(db, best_practice_id)
    row.enabled = bool(enabled)
    row.updated_at = utcnow()
    db.commit()
    return to_dict(db, row)


def get(db: Session, best_practice_id: Any) -> dict[str, Any]:
    return to_dict(db, _row(db, best_practice_id), versions=True)


def get_version(db: Session, best_practice_id: Any, version: int) -> dict[str, Any]:
    row = _row(db, best_practice_id)
    found = db.scalar(
        select(BestPracticeVersion).where(
            BestPracticeVersion.best_practice_id == row.id,
            BestPracticeVersion.version == int(version),
        )
    )
    if found is None:
        raise BestPracticeNotFoundError("best practice version not found")
    return version_dict(found)


def list_best_practices(
    db: Session,
    *,
    enabled_only: bool = False,
    symbol: str | None = None,
    exchange: str | None = None,
    timeframes: Iterable[str] | None = None,
    task_tags: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Best practices, newest change first, optionally filtered by scope.

    A filter on one dimension (say a symbol) keeps rows whose scope names
    that value or leaves the dimension open; dimensions not filtered on are
    ignored, so the Learning page can list "everything for RELIANCE".
    """
    rows = db.scalars(
        select(BestPractice).order_by(BestPractice.updated_at.desc(), BestPractice.id)
    ).all()
    wanted = {
        "symbols": {symbol.upper()} if symbol else None,
        "exchanges": {exchange.upper()} if exchange else None,
        "timeframes": set(timeframes) if timeframes else None,
        "task_tags": set(task_tags) if task_tags else None,
    }
    out: list[dict[str, Any]] = []
    for row in rows:
        if enabled_only and not row.enabled:
            continue
        if not _matches(scope_mod.stored_scope(row.scope), wanted):
            continue
        out.append(to_dict(db, row))
    return out


def _matches(scope: Mapping[str, Any], wanted: Mapping[str, set[str] | None]) -> bool:
    for key, values in wanted.items():
        if values is None:
            continue
        own = set(scope.get(key) or [])
        if own and not own & values:
            return False
    return True
