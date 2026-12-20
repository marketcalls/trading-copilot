"""Preference changes: an approved proposal becomes a validated patch to analysis_prefs.

A preference proposal's content is ``{"changes": {field: value}}`` over the
fields of :class:`app.services.analysis.prefs.AnalysisPrefs` (pivot
strength, balance minimum bars, touches and tolerances, the top-down stack,
preferred indicators and their settings...). The same model that guards the
Settings form guards these changes, so a model-proposed value outside a
field's bounds is refused with the field's own message before the user is
even asked.

Applying a change keeps the previous value of every changed field (the
proposal's ``result_ref``), so the user can undo it. Undo restores only the
fields that still hold the applied value: a field the user changed again
since is left alone and reported.

A few friendlier names are accepted as aliases because a Reflection model
reasons in the user's words: ``pivot_strength`` sets both pivot sides,
``balance_touches`` is ``balance_min_touches``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.services.analysis.prefs import AnalysisPrefs, get_analysis_prefs, save_analysis_prefs

MAX_CHANGED_FIELDS: Final = 10
ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "pivot_strength": ("pivot_left", "pivot_right"),
    "balance_touches": ("balance_min_touches",),
    "balance_tolerance_atr": ("balance_touch_tolerance_atr",),
    "balance_tolerance_pct": ("balance_touch_tolerance_pct",),
    "indicators": ("preferred_indicators",),
    "stack": ("topdown_stack",),
}


class PreferenceError(ValueError):
    """A preference change that cannot be applied (unknown field, out of bounds)."""


def _expand(changes: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, value in changes.items():
        key = str(name).strip()
        for target in ALIASES.get(key, (key,)):
            out[target] = value
    return out


def _explain(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors()[:3]:
        where = ".".join(str(p) for p in error.get("loc", ())) or "value"
        parts.append(f"{where}: {error.get('msg', 'invalid')}")
    return "; ".join(parts) or "invalid preference value"


def validate_changes(db: Session, changes: Any) -> dict[str, Any]:
    """The normalised changed fields, checked over the current prefs. Raises PreferenceError.

    Values come back in their stored (JSON) form, so ``"1H"`` in a stack
    reads ``"1h"`` and an indicator gets its canonical name.
    """
    if not isinstance(changes, Mapping) or not changes:
        raise PreferenceError("a preference change needs at least one field and its new value")
    expanded = _expand(changes)
    if len(expanded) > MAX_CHANGED_FIELDS:
        raise PreferenceError(f"at most {MAX_CHANGED_FIELDS} fields in one change")
    unknown = sorted(set(expanded) - set(AnalysisPrefs.model_fields))
    if unknown:
        raise PreferenceError(f"unknown analysis preference: {', '.join(unknown)}")
    current = get_analysis_prefs(db).model_dump(mode="json")
    try:
        merged = AnalysisPrefs.model_validate({**current, **expanded}).model_dump(mode="json")
    except ValidationError as exc:
        raise PreferenceError(_explain(exc)) from None
    return {key: merged[key] for key in expanded}


def preview(db: Session, changes: Mapping[str, Any]) -> list[dict[str, Any]]:
    """[{field, from, to}] of a validated change against the current prefs."""
    cleaned = validate_changes(db, changes)
    current = get_analysis_prefs(db).model_dump(mode="json")
    return [{"field": k, "from": current.get(k), "to": v} for k, v in cleaned.items()]


def is_current(db: Session, changes: Mapping[str, Any]) -> bool:
    """True when every changed field already holds the proposed value."""
    try:
        cleaned = validate_changes(db, changes)
    except PreferenceError:
        return False
    current = get_analysis_prefs(db).model_dump(mode="json")
    return all(current.get(k) == v for k, v in cleaned.items())


def apply_changes(db: Session, changes: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and save the change; returns {previous, applied} for undo. Commits."""
    cleaned = validate_changes(db, changes)
    before = get_analysis_prefs(db).model_dump(mode="json")
    try:
        saved = save_analysis_prefs(db, cleaned).model_dump(mode="json")
    except (ValidationError, ValueError) as exc:
        message = _explain(exc) if isinstance(exc, ValidationError) else str(exc)
        raise PreferenceError(message) from None
    return {
        "previous": {k: before.get(k) for k in cleaned},
        "applied": {k: saved.get(k) for k in cleaned},
    }


def undo(db: Session, result: Mapping[str, Any]) -> dict[str, Any]:
    """Restore the previous values of an applied change; returns {restored, skipped}. Commits.

    A field whose value is no longer the applied one was changed again
    after the approval; it is skipped rather than overwritten.
    """
    previous = result.get("previous") if isinstance(result, Mapping) else None
    applied = result.get("applied") if isinstance(result, Mapping) else None
    if not isinstance(previous, Mapping) or not isinstance(applied, Mapping):
        raise PreferenceError("this change has nothing to undo")
    current = get_analysis_prefs(db).model_dump(mode="json")
    restore = {k: previous[k] for k in previous if current.get(k) == applied.get(k)}
    skipped = sorted(set(previous) - set(restore))
    if restore:
        try:
            save_analysis_prefs(db, restore)
        except (ValidationError, ValueError) as exc:
            message = _explain(exc) if isinstance(exc, ValidationError) else str(exc)
            raise PreferenceError(message) from None
    return {"restored": restore, "skipped": skipped}


def describe_fields(db: Session) -> list[dict[str, Any]]:
    """Every tunable with its current value and bounds, for the Reflection agent.

    Bounds come from the pydantic field metadata, so they never drift from
    what validate_changes enforces.
    """
    current = get_analysis_prefs(db).model_dump(mode="json")
    out: list[dict[str, Any]] = []
    for name, info in AnalysisPrefs.model_fields.items():
        entry: dict[str, Any] = {"field": name, "current": current.get(name)}
        for meta in info.metadata:
            for bound in ("ge", "gt", "le", "lt"):
                value = getattr(meta, bound, None)
                if value is not None:
                    entry[bound] = value
        out.append(entry)
    return out
