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

One general setting is also accepted: ``answer_style`` (structured_brief,
concise or detailed; Settings, General). It is how a preference about the
length of answers ("keep answers short") becomes something the Analyst is
told on every answer, not only a memory it may cite.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.services.analysis.prefs import AnalysisPrefs, get_analysis_prefs, save_analysis_prefs
from app.services.settings_service import ANSWER_STYLES, SettingsService

MAX_CHANGED_FIELDS: Final = 10
ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "pivot_strength": ("pivot_left", "pivot_right"),
    "balance_touches": ("balance_min_touches",),
    "balance_tolerance_atr": ("balance_touch_tolerance_atr",),
    "balance_tolerance_pct": ("balance_touch_tolerance_pct",),
    "indicators": ("preferred_indicators",),
    "stack": ("topdown_stack",),
    "answer_length": ("answer_style",),
    "balance_touches_by_tf": ("balance_min_touches_by_tf",),
}
# General settings a preference change may set, with their allowed values.
GENERAL_FIELDS: Final[dict[str, tuple[str, ...]]] = {"answer_style": ANSWER_STYLES}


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
    unknown = sorted(set(expanded) - set(AnalysisPrefs.model_fields) - set(GENERAL_FIELDS))
    if unknown:
        raise PreferenceError(f"unknown analysis preference: {', '.join(unknown)}")
    general = {k: v for k, v in expanded.items() if k in GENERAL_FIELDS}
    analysis = {k: v for k, v in expanded.items() if k not in GENERAL_FIELDS}
    out: dict[str, Any] = {}
    for key, value in general.items():
        cleaned_value = str(value).strip().lower() if isinstance(value, str) else value
        if cleaned_value not in GENERAL_FIELDS[key]:
            allowed = ", ".join(GENERAL_FIELDS[key])
            raise PreferenceError(f"{key}: must be one of {allowed}")
        out[key] = cleaned_value
    if analysis:
        current = get_analysis_prefs(db).model_dump(mode="json")
        try:
            merged = AnalysisPrefs.model_validate({**current, **analysis}).model_dump(mode="json")
        except ValidationError as exc:
            raise PreferenceError(_explain(exc)) from None
        out.update({key: merged[key] for key in analysis})
    return {key: out[key] for key in expanded}


def _current(db: Session) -> dict[str, Any]:
    """The analysis prefs and the general settings a change may set, as stored."""
    values = get_analysis_prefs(db).model_dump(mode="json")
    service = SettingsService()
    for key in GENERAL_FIELDS:
        values[key] = service.get(db, key)
    return values


def _save(db: Session, changes: Mapping[str, Any]) -> dict[str, Any]:
    """Store validated changes (analysis prefs and general settings); the new values."""
    analysis = {k: v for k, v in changes.items() if k not in GENERAL_FIELDS}
    try:
        saved = save_analysis_prefs(db, analysis).model_dump(mode="json") if analysis else {}
        service = SettingsService()
        for key in (k for k in changes if k in GENERAL_FIELDS):
            saved[key] = service.set(db, key, changes[key])
    except (ValidationError, ValueError) as exc:
        message = _explain(exc) if isinstance(exc, ValidationError) else str(exc)
        raise PreferenceError(message) from None
    return saved


def preview(db: Session, changes: Mapping[str, Any]) -> list[dict[str, Any]]:
    """[{field, from, to}] of a validated change against the current prefs."""
    cleaned = validate_changes(db, changes)
    current = _current(db)
    return [{"field": k, "from": current.get(k), "to": v} for k, v in cleaned.items()]


def is_current(db: Session, changes: Mapping[str, Any]) -> bool:
    """True when every changed field already holds the proposed value."""
    try:
        cleaned = validate_changes(db, changes)
    except PreferenceError:
        return False
    current = _current(db)
    return all(current.get(k) == v for k, v in cleaned.items())


def apply_changes(db: Session, changes: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and save the change; returns {previous, applied} for undo. Commits."""
    cleaned = validate_changes(db, changes)
    before = _current(db)
    saved = _save(db, cleaned)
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
    current = _current(db)
    restore = {k: previous[k] for k in previous if current.get(k) == applied.get(k)}
    skipped = sorted(set(previous) - set(restore))
    if restore:
        _save(db, restore)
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
    service = SettingsService()
    for key, allowed in GENERAL_FIELDS.items():
        out.append({"field": key, "current": service.get(db, key), "choices": list(allowed)})
    return out
