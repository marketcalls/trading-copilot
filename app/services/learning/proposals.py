"""The proposals queue: create (with dedupe), approve, edit then approve, reject.

Approve everything: a proposal changes nothing until the user decides.
Approving applies it by kind:

* ``memory``: written to Agno's memory table (memory_store) with a link row
  for its scope and proposal;
* ``best_practice``: a new enabled best practice at v1;
* ``preference``: a validated patch to analysis_prefs, keeping the previous
  values for undo;
* ``skill_draft``: kept for Phase 8 (``result_ref`` says it is not active);
  a draft cannot be activated in this phase.

Create rules, keyed on the fingerprint (content.py):

* a pending proposal with the same fingerprint absorbs the new evidence
  (``merged``) instead of adding a second card;
* an approved one whose result still exists is a ``duplicate``;
* a rejected one (or an approved one the user has since removed) is
  ``suppressed`` unless the new evidence names lessons the earlier one did
  not have; then a new pending proposal is created and its evidence records
  the earlier rejection and its reason.

Decisions take a process-wide lock and re-check the status, so a double
click cannot apply a proposal twice.
"""

from __future__ import annotations

import difflib
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import BestPractice, MemoryLink, Proposal
from app.db.models.learning import PROPOSAL_KINDS, PROPOSAL_STATUSES
from app.services.learning import best_practices, preferences
from app.services.learning import content as content_mod
from app.services.learning import memory_store as memory_mod
from app.services.learning import scope as scope_mod
from app.services.learning.content import EvidenceRuleError, ProposalValidationError

__all__ = [
    "CreateResult",
    "EvidenceRuleError",
    "ProposalNotFoundError",
    "ProposalStateError",
    "ProposalValidationError",
    "approve",
    "create",
    "edit_and_approve",
    "existing_knowledge",
    "get",
    "list_proposals",
    "reject",
    "rejected_fingerprints",
    "to_dict",
    "undo_preference",
]

DECIDED: Final[frozenset[str]] = frozenset({"approved", "edited"})
REASON_LIMIT: Final = 1000
MAX_LIST: Final = 500
_decide_lock = threading.Lock()

Outcome = Literal["created", "merged", "duplicate", "suppressed"]


class ProposalNotFoundError(LookupError):
    """No proposal with that id."""


class ProposalStateError(RuntimeError):
    """The proposal is not in a state that allows this decision."""


@dataclass(slots=True)
class CreateResult:
    outcome: Outcome
    proposal: Proposal | None
    reason: str | None = None
    # The earlier proposal that caused a duplicate, suppression or merge.
    existing_id: str | None = None

    @property
    def status(self) -> Literal["created", "duplicate", "suppressed"]:
        """The outcome in the Reflection tools' vocabulary (a merge is a duplicate)."""
        if self.outcome == "merged":
            return "duplicate"
        return self.outcome

    @property
    def proposal_id(self) -> str | None:
        """The new proposal, or the existing one a duplicate or merge refers to."""
        return self.proposal.id if self.proposal is not None else self.existing_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "status": self.status,
            "proposal_id": self.proposal_id,
            "existing_id": self.existing_id,
            "reason": self.reason,
        }


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def to_dict(proposal: Proposal) -> dict[str, Any]:
    scope = scope_mod.stored_scope(proposal.scope)
    return {
        "id": proposal.id,
        "kind": proposal.kind,
        "title": proposal.title,
        "content": proposal.content,
        "scope": scope,
        "scope_label": scope_mod.describe(scope),
        "evidence": proposal.evidence,
        "rationale": proposal.rationale,
        "confidence": proposal.confidence,
        "model": {"provider": proposal.model_provider, "slug": proposal.model_slug},
        "reflection_run_id": proposal.reflection_run_id,
        "status": proposal.status,
        "decided_at": _iso(proposal.decided_at),
        "decision_reason": proposal.decision_reason,
        "result_ref": proposal.result_ref,
        "original_content": proposal.original_content,
        "edit_distance": proposal.edit_distance,
        "fingerprint": proposal.fingerprint,
        "created_at": _iso(proposal.created_at),
        # A skill draft is kept for Phase 8; it never becomes active here.
        "activatable": proposal.kind != "skill_draft",
    }


def get(db: Session, proposal_id: Any) -> Proposal:
    row = db.get(Proposal, str(proposal_id)) if proposal_id else None
    if row is None:
        raise ProposalNotFoundError("proposal not found")
    return row


def list_proposals(
    db: Session,
    *,
    status: str | None = None,
    kind: str | None = None,
    reflection_run_id: str | None = None,
    limit: int = 100,
) -> list[Proposal]:
    """Proposals, newest first (ties by id), optionally by status, kind or run."""
    stmt = select(Proposal)
    if status is not None:
        if status not in PROPOSAL_STATUSES:
            raise ProposalValidationError(f"unknown status: {status}")
        stmt = stmt.where(Proposal.status == status)
    if kind is not None:
        if kind not in PROPOSAL_KINDS:
            raise ProposalValidationError(f"unknown kind: {kind}")
        stmt = stmt.where(Proposal.kind == kind)
    if reflection_run_id is not None:
        stmt = stmt.where(Proposal.reflection_run_id == reflection_run_id)
    stmt = stmt.order_by(Proposal.created_at.desc(), Proposal.id).limit(
        max(1, min(int(limit), MAX_LIST))
    )
    return list(db.scalars(stmt))


def existing_knowledge(db: Session, store: memory_mod.MemoryStore | None = None) -> dict[str, Any]:
    """What is already approved, pending or rejected (see knowledge.py).

    Without ``store`` the memory store next to the session's database is used.
    """
    from app.services.learning import knowledge

    if store is None:
        store = memory_mod.memory_store_for_session(db)
    return knowledge.existing_knowledge(db, store)


def rejected_fingerprints(db: Session) -> list[dict[str, Any]]:
    """Rejected proposals as {fingerprint, kind, title, lesson_ids, reason}, newest first."""
    rows = list_proposals(db, status="rejected", limit=MAX_LIST)
    return [
        {
            "fingerprint": r.fingerprint,
            "kind": r.kind,
            "title": r.title,
            "lesson_ids": sorted(content_mod.lesson_ids(r.evidence)),
            "reason": r.decision_reason,
        }
        for r in rows
    ]


# Create.


def _still_applied(db: Session, proposal: Proposal) -> bool:
    """Whether what an approval created still exists (the user may have removed it)."""
    ref = proposal.result_ref if isinstance(proposal.result_ref, Mapping) else {}
    if proposal.kind == "memory":
        memory_id = ref.get("memory_id")
        return bool(memory_id) and db.get(MemoryLink, str(memory_id)) is not None
    if proposal.kind == "best_practice":
        row = db.get(BestPractice, str(ref.get("best_practice_id") or ""))
        return row is not None and row.enabled
    if proposal.kind == "preference":
        applied = ref.get("applied")
        return isinstance(applied, Mapping) and preferences.is_current(db, applied)
    return True


def _same_fingerprint(db: Session, fingerprint: str) -> list[Proposal]:
    return list(
        db.scalars(
            select(Proposal)
            .where(Proposal.fingerprint == fingerprint)
            .order_by(Proposal.created_at.desc(), Proposal.id)
        )
    )


def create(
    db: Session,
    kind: str,
    *,
    title: Any,
    content: Any,
    scope: Any = None,
    evidence: Any,
    rationale: Any = None,
    confidence: Any = None,
    model_provider: str | None = None,
    model_slug: str | None = None,
    reflection_run_id: str | None = None,
) -> CreateResult:
    """Validate and queue a proposal. Commits.

    Raises ProposalValidationError (EvidenceRuleError for too little
    evidence) with a message the Reflection agent can act on.
    """
    if kind not in PROPOSAL_KINDS:
        raise ProposalValidationError(f"unknown proposal kind: {kind}")
    try:
        clean_scope = scope_mod.normalise_scope(scope)
    except scope_mod.ScopeError as exc:
        raise ProposalValidationError(str(exc)) from None
    clean_title = content_mod.clean_title(title)
    clean_content = content_mod.clean_content(db, kind, content)
    clean_evidence = content_mod.clean_evidence(db, evidence)
    content_mod.check_evidence_rule(kind, clean_evidence)
    fingerprint = content_mod.fingerprint(kind, clean_content, clean_scope)
    new_lessons = content_mod.lesson_ids(clean_evidence)

    earlier = _same_fingerprint(db, fingerprint)
    pending = next((p for p in earlier if p.status == "pending"), None)
    if pending is not None:
        pending.evidence = content_mod.merge_evidence(pending.evidence or {}, clean_evidence)
        if not pending.rationale:
            pending.rationale = content_mod.clean_rationale(rationale)
        db.commit()
        return CreateResult(
            "merged",
            pending,
            "the same proposal is already waiting for review; its evidence was updated",
            pending.id,
        )
    previously_rejected: dict[str, Any] | None = None
    for row in earlier:
        if row.status in DECIDED and _still_applied(db, row):
            return CreateResult(
                "duplicate", None, "this is already approved and in use", existing_id=row.id
            )
        seen = content_mod.lesson_ids(row.evidence)
        if not new_lessons - seen:
            what = "rejected" if row.status == "rejected" else "approved and later removed"
            reason = f"the user {what} this before"
            if row.decision_reason:
                reason += f" (reason: {row.decision_reason})"
            return CreateResult(
                "suppressed",
                None,
                reason + "; propose it again only with lessons that were not part of it",
                row.id,
            )
        if previously_rejected is None:
            previously_rejected = {
                "proposal_id": row.id,
                "status": row.status,
                "reason": row.decision_reason,
                "new_lesson_ids": sorted(new_lessons - seen),
            }
    if previously_rejected is not None:
        clean_evidence["previously_rejected"] = previously_rejected
    proposal = Proposal(
        id=str(uuid.uuid4()),
        kind=kind,
        title=clean_title,
        content=clean_content,
        scope=clean_scope,
        evidence=clean_evidence,
        rationale=content_mod.clean_rationale(rationale),
        confidence=content_mod.clean_confidence(confidence),
        model_provider=(model_provider or None) and str(model_provider)[:16],
        model_slug=(model_slug or None) and str(model_slug)[:128],
        reflection_run_id=reflection_run_id,
        status="pending",
        fingerprint=fingerprint,
        created_at=utcnow(),
    )
    db.add(proposal)
    db.commit()
    return CreateResult("created", proposal, None, previous_id(previously_rejected))


def previous_id(previously: Mapping[str, Any] | None) -> str | None:
    return str(previously["proposal_id"]) if previously else None


# Decisions.


def _pending(db: Session, proposal_id: Any) -> Proposal:
    row = get(db, proposal_id)
    db.refresh(row)
    if row.status != "pending":
        raise ProposalStateError(f"this proposal is already {row.status}")
    return row


def _apply(
    db: Session,
    proposal: Proposal,
    title: str,
    content: Mapping[str, Any],
    scope: Mapping[str, Any],
    store: memory_mod.MemoryStore | None,
) -> dict[str, Any]:
    """Make the approved proposal take effect (not committed for app-DB kinds)."""
    if proposal.kind == "memory":
        if store is None:
            raise ProposalStateError("the memory store is not available")
        memory = memory_mod.add_memory(
            db,
            store,
            str(content["memory"]),
            content.get("topics") or [],
            scope,
            proposal.id,
            commit=False,
        )
        return {"memory_id": memory["id"]}
    if proposal.kind == "best_practice":
        row = best_practices.create_from_proposal(
            db, proposal, title=title, content=content, scope=scope, commit=False
        )
        return {"best_practice_id": row.id, "version": row.current_version}
    if proposal.kind == "preference":
        try:
            return preferences.apply_changes(db, content["changes"])
        except preferences.PreferenceError as exc:
            raise ProposalValidationError(str(exc)) from None
    return {"kept": True, "activated": False, "note": "skill drafts are completed in Phase 8"}


def _undo_apply(db: Session, proposal: Proposal, ref: Mapping[str, Any], store: Any) -> None:
    """Best-effort rollback of an apply whose proposal row could not be saved."""
    try:
        if proposal.kind == "memory" and store is not None and ref.get("memory_id"):
            store.delete(str(ref["memory_id"]))
        elif proposal.kind == "preference":
            preferences.undo(db, ref)
    except Exception:  # pragma: no cover - logged by the caller's handler
        db.rollback()


def _decide(
    db: Session,
    proposal: Proposal,
    status: str,
    title: str,
    content: dict[str, Any],
    scope: dict[str, Any],
    store: memory_mod.MemoryStore | None,
    reason: str | None,
) -> Proposal:
    ref = _apply(db, proposal, title, content, scope, store)
    try:
        if status == "edited":
            original = content_mod.content_text(
                proposal.title, proposal.content, scope_mod.stored_scope(proposal.scope)
            )
            edited = content_mod.content_text(title, content, scope)
            proposal.original_content = {
                "title": proposal.title,
                "content": proposal.content,
                "scope": proposal.scope,
            }
            proposal.edit_distance = round(
                1 - difflib.SequenceMatcher(None, original, edited).ratio(), 4
            )
            proposal.title, proposal.content, proposal.scope = title, content, scope
        proposal.status = status
        proposal.decided_at = utcnow()
        proposal.decision_reason = reason
        proposal.result_ref = ref
        db.commit()
    except Exception:
        db.rollback()
        _undo_apply(db, proposal, ref, store)
        raise
    return proposal


def _reason(value: Any) -> str | None:
    if value is None:
        return None
    text = content_mod.clean_text(value, REASON_LIMIT) if isinstance(value, str) else ""
    return text or None


def approve(
    db: Session,
    proposal_id: Any,
    *,
    memory_store: memory_mod.MemoryStore | None = None,
) -> Proposal:
    """Approve as proposed and apply it. Commits. A memory needs ``memory_store``."""
    with _decide_lock:
        proposal = _pending(db, proposal_id)
        return _decide(
            db,
            proposal,
            "approved",
            proposal.title,
            dict(proposal.content),
            scope_mod.stored_scope(proposal.scope),
            memory_store,
            None,
        )


def edit_and_approve(
    db: Session,
    proposal_id: Any,
    *,
    title: Any = None,
    content: Any = None,
    scope: Any = None,
    reason: Any = None,
    memory_store: memory_mod.MemoryStore | None = None,
) -> Proposal:
    """Approve with the user's edits (status ``edited``). Commits.

    Edited content is validated like a new proposal of the same kind; the
    original is kept in ``original_content`` and the change measured in
    ``edit_distance``. Evidence stays as proposed.
    """
    with _decide_lock:
        proposal = _pending(db, proposal_id)
        new_title = content_mod.clean_title(title) if title is not None else proposal.title
        merged = {**proposal.content, **content} if isinstance(content, Mapping) else None
        new_content = content_mod.clean_content(
            db, proposal.kind, merged if merged is not None else proposal.content
        )
        try:
            new_scope = (
                scope_mod.normalise_scope(scope)
                if scope is not None
                else scope_mod.stored_scope(proposal.scope)
            )
        except scope_mod.ScopeError as exc:
            raise ProposalValidationError(str(exc)) from None
        return _decide(
            db,
            proposal,
            "edited",
            new_title,
            new_content,
            new_scope,
            memory_store,
            _reason(reason),
        )


def reject(db: Session, proposal_id: Any, reason: Any = None) -> Proposal:
    """Reject with an optional reason; the fingerprint is remembered. Commits."""
    with _decide_lock:
        proposal = _pending(db, proposal_id)
        proposal.status = "rejected"
        proposal.decided_at = utcnow()
        proposal.decision_reason = _reason(reason)
        db.commit()
        return proposal


def undo_preference(db: Session, proposal_id: Any) -> dict[str, Any]:
    """Undo an approved preference change (fields changed since are skipped). Commits."""
    with _decide_lock:
        proposal = get(db, proposal_id)
        if proposal.kind != "preference" or proposal.status not in DECIDED:
            raise ProposalStateError("only an approved preference change can be undone")
        ref = dict(proposal.result_ref or {})
        if ref.get("undone_at"):
            raise ProposalStateError("this change was already undone")
        try:
            outcome = preferences.undo(db, ref)
        except preferences.PreferenceError as exc:
            raise ProposalStateError(str(exc)) from None
        ref["undone_at"] = utcnow().isoformat()
        ref["undo"] = outcome
        proposal.result_ref = ref
        db.commit()
        return outcome
