"""View models of the Skills pages: rows of the skill tables shaped for the templates.

Read only. The page routes (app/api/routes/skills_pages.py) render these
dicts; every write (test, approve, reject, roll back, enable, disable,
import, build) goes through the JSON API and app/services/skills/.

Why plain SQL on the contract tables instead of the ORM classes: the tables
and their columns (migration 0010_skills) are the shared contract between
the Skills services and this page, so the page only depends on the names
fixed there. ``SELECT *`` keeps it tolerant of extra columns, and JSON
columns are decoded here whether the driver returns text or objects.

Everything here is data from a model or the user. Nothing is marked safe:
the templates autoescape it, and URLs are built only from ids that passed
:func:`safe_id`, through the authenticated attachment routes.
"""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.db.models import Attachment, Lesson
from app.services.attachments.service import urls as attachment_urls
from app.services.skills.markdown import plain_notes
from app.services.skills.service import LOW_PASS_RATE as SERVICE_LOW_PASS_RATE

logger = logging.getLogger(__name__)

_SAFE_ID: Final = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
TRIGGER_KEYS: Final[tuple[tuple[str, str], ...]] = (
    ("symbols", "Symbols"),
    ("exchanges", "Exchanges"),
    ("timeframes", "Timeframes"),
    ("task_tags", "Task tags"),
    ("phrases", "Phrases"),
)
# Older or hand-written specs sometimes use a shorter key.
_TRIGGER_ALIASES: Final[dict[str, str]] = {"tags": "task_tags", "keywords": "phrases"}
VERSION_STATUSES: Final = ("draft", "testing", "approved", "rejected", "superseded")
# Versions that still wait for a decision.
OPEN_STATUSES: Final = frozenset({"draft", "testing"})
# Versions that were approved once and can be made current again.
ROLLBACK_STATUSES: Final = frozenset({"approved", "superseded"})
OUTCOMES: Final = ("passed", "partial", "failed", "skipped")
_OUTCOME_ALIASES: Final[dict[str, str]] = {"pass": "passed", "fail": "failed", "skip": "skipped"}
# Test run states that never count as a finished replay.
_UNFINISHED_RUN: Final = frozenset({"running", "error"})
# Below this the approve panel warns (the user may still approve). The same
# threshold as the API's low_pass_rate flag, so the page and the API agree.
LOW_PASS_RATE: Final = SERVICE_LOW_PASS_RATE
LIBRARY_FILTERS: Final[tuple[tuple[str, str], ...]] = (
    ("", "Any"),
    ("enabled", "Enabled"),
    ("disabled", "Disabled"),
    ("review", "Waiting for review"),
    ("unapproved", "Never approved"),
)
BUILDER_RUNS_LIMIT: Final = 10
TEST_RUNS_PER_VERSION: Final = 10
RESULTS_PER_RUN: Final = 500
TEXT_LIMIT: Final = 20_000
# A replay that has been 'running' this long is dead (the page's poll gives up sooner).
STALE_RUN: Final = timedelta(minutes=15)


class SkillsUnavailableError(RuntimeError):
    """The skill tables are missing (migration 0010 not applied yet)."""


def safe_id(value: Any) -> str | None:
    """The id as text when it is safe in a URL path segment or a DOM id, else None."""
    text_value = str(value if value is not None else "")
    return text_value if _SAFE_ID.match(text_value) else None


def iso(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value).replace(" ", "T", 1)


def _decode(value: Any) -> Any:
    """A JSON column's value: decoded when the driver returned text."""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _rows(db: Session, sql: str, **params: Any) -> list[dict[str, Any]]:
    try:
        result = db.execute(text(sql), params)
    except (OperationalError, ProgrammingError) as exc:
        db.rollback()
        raise SkillsUnavailableError(str(exc)) from exc
    return [dict(row._mapping) for row in result]


def _in_clause(prefix: str, values: Sequence[Any]) -> tuple[str, dict[str, Any]]:
    """A ``(:p0, :p1, ...)`` list with its bound parameters (never formatted values)."""
    names = [f"{prefix}{i}" for i in range(len(values))]
    return "(" + ", ".join(f":{n}" for n in names) + ")", dict(zip(names, values, strict=True))


def _str(value: Any, limit: int = TEXT_LIMIT) -> str:
    if value is None:
        return ""
    return str(value)[:limit]


def _str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if not isinstance(value, Iterable) or isinstance(value, Mapping):
        return []
    return [str(item).strip() for item in value if item is not None and str(item).strip()]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except ValueError:
        return None


def rate(value: Any) -> float | None:
    """A pass rate as a 0..1 fraction (a stored percentage is scaled down)."""
    number = _number(value)
    if number is None:
        return None
    return number / 100.0 if number > 1.0 else number


def percent(value: float | None) -> str | None:
    return None if value is None else f"{round(value * 100)}%"


def model_label(row: Mapping[str, Any]) -> str | None:
    provider = row.get("model_provider")
    slug = row.get("model_slug") or row.get("model_id") or row.get("model")
    if provider and slug:
        return f"{provider}/{slug}"
    return (str(slug) if slug else None) or (str(provider) if provider else None)


# Spec parts.


def triggers_view(raw: Any) -> dict[str, Any]:
    """Trigger lists by key, plus a short summary and an "everywhere" flag."""
    data = _decode(raw)
    values: dict[str, list[str]] = {key: [] for key, _ in TRIGGER_KEYS}
    if isinstance(data, Mapping):
        for key, item in data.items():
            name = _TRIGGER_ALIASES.get(str(key), str(key))
            if name in values:
                values[name].extend(_str_list(item))
    parts = [f"{label}: {', '.join(values[key])}" for key, label in TRIGGER_KEYS if values[key]]
    return {
        **values,
        "is_global": not any(values.values()),
        "summary": "; ".join(parts) if parts else "Every chart",
    }


def steps_view(raw: Any) -> list[dict[str, Any]]:
    """Steps as {text, tool, params}; a plain string is a step without a tool."""
    data = _decode(raw)
    if isinstance(data, Mapping):
        data = data.get("steps", [])
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for item in data:
        if isinstance(item, str) and item.strip():
            out.append({"text": item.strip(), "tool": None, "params": None})
        elif isinstance(item, Mapping):
            body = item.get("text") or item.get("instruction") or item.get("step") or ""
            tool = item.get("tool")
            params = item.get("params")
            out.append(
                {
                    "text": _str(body),
                    "tool": _str(tool, 120) or None,
                    "params": dict(params) if isinstance(params, Mapping) and params else None,
                }
            )
    return out


def _flatten(prefix: str, value: Any, out: dict[str, str]) -> None:
    if isinstance(value, Mapping) and value:
        for key in sorted(value, key=str):
            _flatten(f"{prefix}.{key}" if prefix else str(key), value[key], out)
        return
    if isinstance(value, str):
        out[prefix] = value
    else:
        out[prefix] = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def params_view(raw: Any) -> dict[str, str]:
    """Tool parameters flattened to ``{"tool.param": "value"}``, sorted by key."""
    data = _decode(raw)
    out: dict[str, str] = {}
    if isinstance(data, Mapping):
        _flatten("", data, out)
    return out


def _params_json(raw: Any) -> str:
    data = _decode(raw)
    return json.dumps(data if isinstance(data, Mapping) else {}, indent=2, sort_keys=True)


# Test runs.


def _outcome(entry: Mapping[str, Any]) -> str:
    """passed, partial, failed or skipped.

    The replay engine stores passed, failed or skipped per lesson with a
    0..1 score; a failed lesson that still earned some credit is shown as
    partial, so near misses stand out from drawings the skill never found.
    """
    raw = str(entry.get("status") or entry.get("outcome") or "").lower()
    raw = _OUTCOME_ALIASES.get(raw, raw)
    if raw not in OUTCOMES:
        passed = entry.get("passed")
        raw = ("passed" if passed else "failed") if isinstance(passed, bool) else "failed"
    if raw == "failed":
        score = _number(entry.get("score"))
        if score is not None and 0.0 < score < 1.0:
            return "partial"
    return raw


def _component(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """One measured distance of a drawing: price edges in ATR, times in bars."""
    distance = _number(item.get("distance"))
    if distance is None:
        return None
    unit = "bars" if str(item.get("unit") or "") == "bars" else "ATR"
    passed = item.get("passed")
    return {
        "name": _str(item.get("name"), 60) or "distance",
        "distance": distance,
        "unit": unit,
        "tolerance": _number(item.get("tolerance")),
        "credit": _number(item.get("credit")),
        "passed": passed if isinstance(passed, bool) else None,
    }


def _deltas(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Geometry deltas of one lesson result: one row per drawing the lesson judged.

    Each row names the drawing (kind, side, and whether you kept or rejected
    it), whether the skill matched it, and the distances of the closest
    candidate drawing: price edges in ATR units and times in bars.
    """
    raw = entry.get("details")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw[:50]:
        if not isinstance(item, Mapping):
            continue
        label = " ".join(
            _str(item.get(key), 40).replace("_", " ")
            for key in ("side", "kind")
            if item.get(key) and item.get(key) != "none"
        )
        closest = item.get("closest")
        components: list[dict[str, Any]] = []
        if isinstance(closest, Mapping) and isinstance(closest.get("components"), list):
            components = [
                c
                for c in (
                    _component(x) for x in closest["components"][:12] if isinstance(x, Mapping)
                )
                if c is not None
            ]
        matched = item.get("passed")
        out.append(
            {
                "label": label or "Drawing",
                "rejected": item.get("outcome") == "rejected",
                "matched": matched if isinstance(matched, bool) else None,
                "score": _number(item.get("score")),
                "components": components,
                "note": _str(item.get("reason"), 300) or None,
            }
        )
    return out


def _result_entries(raw: Any) -> list[Mapping[str, Any]]:
    data = _decode(raw)
    if isinstance(data, Mapping):
        data = data.get("lessons") or data.get("results") or []
    if not isinstance(data, list):
        return []
    return [item for item in data[:RESULTS_PER_RUN] if isinstance(item, Mapping)]


def replay_run_view(row: Mapping[str, Any], lessons: Mapping[str, Lesson]) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    counts = dict.fromkeys(OUTCOMES, 0)
    for entry in _result_entries(row.get("results")):
        outcome = _outcome(entry)
        counts[outcome] += 1
        lesson_id = safe_id(entry.get("lesson_id"))
        lesson = lessons.get(lesson_id) if lesson_id else None
        chart = " ".join(
            _str(part, 64)
            for part in (
                entry.get("symbol") or (lesson.symbol if lesson else None),
                entry.get("timeframe") or (lesson.timeframe if lesson else None),
            )
            if part
        )
        score = _number(entry.get("score"))
        results.append(
            {
                "lesson_id": lesson_id,
                "lesson_title": lesson.title if lesson else _str(entry.get("title"), 200) or None,
                "lesson_exists": lesson is not None,
                "chart": chart,
                "outcome": outcome,
                "score": score,
                "reason": _str(entry.get("reason"), 1000) or None,
                "partial_window": entry.get("partial_window") is True,
                "deltas": _deltas(entry),
            }
        )
    status = _str(row.get("status"), 32) or "unknown"
    pass_rate = rate(row.get("pass_rate"))
    previous = rate(row.get("previous_pass_rate"))
    tolerance = _decode(row.get("tolerance"))
    tol = tolerance if isinstance(tolerance, Mapping) else {}
    change = None if pass_rate is None or previous is None else pass_rate - previous
    matched = int(_number(row.get("lessons_matched")) or 0)
    skipped = int(_number(row.get("lessons_skipped")) or 0)
    baseline = tol.get("baseline") if isinstance(tol.get("baseline"), Mapping) else None
    return {
        "id": safe_id(row.get("id")),
        "skill_version_id": safe_id(row.get("skill_version_id")),
        "status": status,
        "finished": finished_run(row),
        "running": status == "running" and not row.get("finished_at") and not _stale(row),
        "lessons_total": int(_number(row.get("lessons_total")) or 0),
        "lessons_matched": matched,
        "lessons_passed": int(_number(row.get("lessons_passed")) or 0),
        "lessons_skipped": skipped,
        # The pass rate's denominator: matching lessons that could be replayed.
        "lessons_evaluated": max(0, matched - skipped),
        "pass_rate": pass_rate,
        "pass_rate_label": percent(pass_rate),
        "previous_pass_rate": previous,
        "previous_pass_rate_label": percent(previous),
        "change_label": None if change is None else f"{round(change * 100):+d} points",
        "change_sign": 0 if change is None or abs(change) < 1e-9 else (1 if change > 0 else -1),
        "baseline": _baseline_view(baseline),
        "tolerance_atr": _number(tol.get("price_atr", tol.get("atr"))),
        "tolerance_bars": _number(tol.get("time_bars", tol.get("bars"))),
        "started_at": iso(row.get("started_at")),
        "finished_at": iso(row.get("finished_at")),
        "counts": counts,
        "results": results,
    }


def _stale(row: Mapping[str, Any]) -> bool:
    """A 'running' run older than any real replay: its process died (startup sweeps these)."""
    started = row.get("started_at")
    if isinstance(started, str):
        try:
            started = datetime.fromisoformat(started.replace(" ", "T", 1))
        except ValueError:
            return False
    if not isinstance(started, datetime):
        return False
    moment = started if started.tzinfo is not None else started.replace(tzinfo=UTC)
    return datetime.now(UTC) - moment > STALE_RUN


def _baseline_view(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """What a run was compared with, for the label "against v2, the current version"."""
    if raw is None:
        return None
    version = _number(raw.get("version"))
    if version is None:
        return None
    role = "the current version" if raw.get("role") == "current" else "an earlier approved version"
    tol = raw.get("tolerance") if isinstance(raw.get("tolerance"), Mapping) else {}
    return {
        "version": int(version),
        "label": f"v{int(version)}, {role}",
        "error": _str(raw.get("error"), 300) or None,
        "tolerance_atr": _number(tol.get("price_atr")),
        "tolerance_bars": _number(tol.get("time_bars")),
    }


def low_rate(run: Mapping[str, Any] | None) -> bool:
    """Whether a finished run should warn: a low pass rate, or none at all.

    A run with no pass rate checked no lesson (none matched, or every match
    was skipped because its bars are not cached), so it vouches for nothing.
    """
    if not run:
        return False
    value = run.get("pass_rate")
    return value is None or value < LOW_PASS_RATE


def finished_run(row: Mapping[str, Any]) -> bool:
    status = str(row.get("status") or "").lower()
    return bool(row.get("finished_at")) and status not in _UNFINISHED_RUN


# Lookups.


def _lessons(db: Session, user_id: int, ids: Iterable[str | None]) -> dict[str, Lesson]:
    wanted = sorted({i for i in ids if i})
    if not wanted:
        return {}
    rows = db.scalars(select(Lesson).where(Lesson.id.in_(wanted), Lesson.user_id == user_id))
    return {row.id: row for row in rows}


def _attachments(db: Session, user_id: int, ids: Iterable[str | None]) -> dict[str, Attachment]:
    wanted = sorted({i for i in ids if i})
    if not wanted:
        return {}
    rows = db.scalars(
        select(Attachment).where(Attachment.id.in_(wanted), Attachment.user_id == user_id)
    )
    return {row.id: row for row in rows}


# Skills with the name of the persona they are scoped to (shown on the
# cards; the id alone means nothing to the user, and a deleted persona has
# no name).
_SKILLS_SELECT = (
    "SELECT skills.*, personas.name AS persona_scope_name FROM skills"
    " LEFT JOIN personas ON personas.id = skills.persona_scope"
)


def _skill_row(db: Session, skill_id: str) -> dict[str, Any] | None:
    rows = _rows(db, f"{_SKILLS_SELECT} WHERE skills.id = :id", id=skill_id)
    return rows[0] if rows else None


def _versions(db: Session, skill_ids: Sequence[Any]) -> dict[Any, list[dict[str, Any]]]:
    out: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    if not skill_ids:
        return out
    clause, params = _in_clause("s", list(skill_ids))
    for row in _rows(
        db,
        f"SELECT * FROM skill_versions WHERE skill_id IN {clause} ORDER BY version DESC",  # noqa: S608 (bound placeholders only)
        **params,
    ):
        out[row["skill_id"]].append(row)
    return out


def _test_runs(db: Session, version_ids: Sequence[Any]) -> dict[Any, list[dict[str, Any]]]:
    out: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    if not version_ids:
        return out
    clause, params = _in_clause("v", list(version_ids))
    for row in _rows(
        db,
        f"SELECT * FROM skill_test_runs WHERE skill_version_id IN {clause} "  # noqa: S608 (bound placeholders only)
        "ORDER BY started_at DESC, id DESC",
        **params,
    ):
        out[row["skill_version_id"]].append(row)
    return out


def _examples(db: Session, version_ids: Sequence[Any]) -> dict[Any, list[dict[str, Any]]]:
    out: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    if not version_ids:
        return out
    clause, params = _in_clause("v", list(version_ids))
    for row in _rows(
        db,
        f"SELECT * FROM skill_examples WHERE skill_version_id IN {clause}",  # noqa: S608 (bound placeholders only)
        **params,
    ):
        out[row["skill_version_id"]].append(row)
    return out


# Library.


def _current(skill: Mapping[str, Any], versions: list[dict[str, Any]]) -> dict[str, Any] | None:
    current = skill.get("current_version")
    for row in versions:
        if current is not None and row.get("version") == current:
            return row
    return None


def library_item(
    skill: Mapping[str, Any],
    versions: list[dict[str, Any]],
    runs: Mapping[Any, list[dict[str, Any]]],
) -> dict[str, Any]:
    current = _current(skill, versions)
    latest = versions[0] if versions else None
    shown = current or latest
    pending = [v for v in versions if v.get("status") in OPEN_STATUSES]
    last_run: dict[str, Any] | None = None
    for row in versions:
        finished = [r for r in runs.get(row["id"], []) if finished_run(r)]
        if finished:
            last_run = {**finished[0], "version": row.get("version")}
            break
    pass_rate = rate(last_run.get("pass_rate")) if last_run else None
    return {
        "id": safe_id(skill.get("id")),
        "name": _str(skill.get("name"), 64),
        "title": _str(skill.get("title"), 200) or _str(skill.get("name"), 64),
        "enabled": bool(skill.get("enabled")),
        "current_version": current.get("version") if current else None,
        "latest_version": latest.get("version") if latest else None,
        "latest_status": _str(latest.get("status"), 16) if latest else None,
        "pending_versions": [v.get("version") for v in pending],
        "persona_scope": _str(skill.get("persona_scope"), 64) or None,
        "persona_scope_name": _str(skill.get("persona_scope_name"), 60) or None,
        "description": _str(shown.get("description"), 1024) if shown else "",
        "triggers": triggers_view(shown.get("triggers") if shown else None),
        "last_pass_rate": pass_rate,
        "last_pass_rate_label": percent(pass_rate),
        "last_test_version": last_run.get("version") if last_run else None,
        "last_tested_at": iso(last_run.get("finished_at")) if last_run else None,
        "low_pass_rate": last_run is not None and (pass_rate is None or pass_rate < LOW_PASS_RATE),
        "updated_at": iso(skill.get("updated_at")),
    }


def _matches(item: Mapping[str, Any], filters: Mapping[str, str]) -> bool:
    status = filters.get("status") or ""
    if status == "enabled" and not (item["enabled"] and item["current_version"] is not None):
        return False
    if status == "disabled" and item["enabled"]:
        return False
    if status == "review" and not item["pending_versions"]:
        return False
    if status == "unapproved" and item["current_version"] is not None:
        return False
    timeframe = (filters.get("timeframe") or "").strip().lower()
    if timeframe and timeframe not in {t.lower() for t in item["triggers"]["timeframes"]}:
        return False
    tag = (filters.get("tag") or "").strip().lower()
    if tag and tag not in {t.lower() for t in item["triggers"]["task_tags"]}:
        return False
    query = (filters.get("q") or "").strip().lower()
    if query:
        haystack = " ".join(
            [item["name"], item["title"], item["description"], item["triggers"]["summary"]]
        ).lower()
        if query not in haystack:
            return False
    return True


def _skill_items(db: Session, skills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    versions = _versions(db, [s["id"] for s in skills])
    version_ids = [v["id"] for rows in versions.values() for v in rows]
    runs = _test_runs(db, version_ids)
    return [library_item(skill, versions.get(skill["id"], []), runs) for skill in skills]


def library(db: Session, filters: Mapping[str, str]) -> dict[str, Any]:
    """The library list (filtered), the filter choices and recent builder runs."""
    skills = _rows(db, f"{_SKILLS_SELECT} ORDER BY skills.updated_at DESC, skills.name")
    items = _skill_items(db, skills)
    timeframes = sorted({t for item in items for t in item["triggers"]["timeframes"]})
    tags = sorted({t for item in items for t in item["triggers"]["task_tags"]})
    shown = [item for item in items if _matches(item, filters)]
    return {
        "skills": shown,
        "total": len(items),
        "filter_choices": {"status": LIBRARY_FILTERS, "timeframes": timeframes, "tags": tags},
        "builder_runs": builder_runs(db),
    }


def library_card(db: Session, skill_id: str) -> dict[str, Any] | None:
    skill = _skill_row(db, skill_id)
    if skill is None:
        return None
    return _skill_items(db, [skill])[0]


def builder_runs(db: Session) -> list[dict[str, Any]]:
    try:
        rows = _rows(
            db,
            "SELECT * FROM skill_builder_runs ORDER BY started_at DESC LIMIT :limit",
            limit=BUILDER_RUNS_LIMIT,
        )
    except SkillsUnavailableError:
        return []
    return [
        {
            "id": safe_id(row.get("id")),
            "trigger": _str(row.get("trigger"), 32) or None,
            "status": _str(row.get("status"), 32) or "unknown",
            # Model text in Markdown, shown as plain text: no literal "**".
            "summary": plain_notes(_str(row.get("summary"), 4000)) or None,
            "model": model_label(row),
            "started_at": iso(row.get("started_at")),
            "finished_at": iso(row.get("finished_at")),
        }
        for row in rows
    ]


# Detail.


def _example_views(
    rows: list[dict[str, Any]],
    lessons: Mapping[str, Lesson],
    attachments: Mapping[str, Attachment],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        kind = _str(row.get("kind"), 32)
        ref = safe_id(row.get("ref_id"))
        caption = _str(row.get("caption"), 300) or None
        if kind == "attachment":
            attachment = attachments.get(ref) if ref else None
            if attachment is None:
                out.append({"kind": kind, "ref_id": ref, "missing": True, "caption": caption})
                continue
            out.append(
                {
                    "kind": kind,
                    "ref_id": ref,
                    "missing": False,
                    "caption": caption,
                    **attachment_urls(attachment.id, attachment.mime),
                }
            )
            continue
        lesson = lessons.get(ref) if ref else None
        out.append(
            {
                "kind": kind if kind in {"lesson", "chart_snapshot"} else "lesson",
                "ref_id": ref,
                "missing": lesson is None,
                "lesson_id": lesson.id if lesson else None,
                "title": lesson.title if lesson else None,
                "chart": " ".join(
                    p for p in (lesson.symbol, lesson.exchange, lesson.timeframe) if p
                )
                if lesson
                else "",
                "caption": caption,
            }
        )
    return out


def _version_view(
    row: Mapping[str, Any],
    *,
    current_version: Any,
    runs: list[dict[str, Any]],
    examples: list[dict[str, Any]],
    lessons: Mapping[str, Lesson],
    attachments: Mapping[str, Attachment],
) -> dict[str, Any]:
    status = _str(row.get("status"), 16) or "draft"
    run_views = [replay_run_view(r, lessons) for r in runs[:TEST_RUNS_PER_VERSION]]
    latest_finished = next((r for r in run_views if r["finished"]), None)
    version = row.get("version")
    is_current = current_version is not None and version == current_version
    return {
        "id": safe_id(row.get("id")),
        "version": version,
        "title": _str(row.get("title"), 200),
        "status": status,
        "is_current": is_current,
        "description": _str(row.get("description"), 1024),
        "triggers": triggers_view(row.get("triggers")),
        "steps": steps_view(row.get("steps")),
        "params": params_view(row.get("tool_params")),
        # The raw tool parameters as JSON, the start of an edit in the app.
        "params_json": _params_json(row.get("tool_params")),
        "allowed_tools": _str_list(_decode(row.get("allowed_tools"))),
        "body_markdown": _str(row.get("body_markdown")),
        "source": _str(row.get("source"), 16) or None,
        "source_proposal_id": safe_id(row.get("source_proposal_id")),
        "builder_run_id": safe_id(row.get("builder_run_id")),
        "model": model_label(row),
        "change_summary": _str(row.get("change_summary"), 2000) or None,
        "created_at": iso(row.get("created_at")),
        "decided_at": iso(row.get("decided_at")),
        "decision_reason": _str(row.get("decision_reason"), 1000) or None,
        "examples": _example_views(examples, lessons, attachments),
        "test_runs": run_views,
        "latest_test": latest_finished,
        "test_running": any(r["running"] for r in run_views),
        "can_test": status not in {"rejected"},
        "can_decide": status in OPEN_STATUSES,
        "can_approve": status in OPEN_STATUSES and latest_finished is not None,
        "low_pass_rate": low_rate(latest_finished),
        "no_lessons_checked": bool(latest_finished and latest_finished["lessons_evaluated"] == 0),
        "can_rollback": status in ROLLBACK_STATUSES and not is_current,
    }


def diff_data(version: Mapping[str, Any]) -> dict[str, Any]:
    """The fields the browser's diff helper compares (static/js/skills/diff.js)."""
    triggers = version["triggers"]
    return {
        "version": version["version"],
        "status": version["status"],
        "title": version["title"],
        "description": version["description"],
        "triggers": {key: triggers[key] for key, _ in TRIGGER_KEYS},
        "steps": [
            {"text": s["text"], "tool": s["tool"], "params": s["params"]} for s in version["steps"]
        ],
        "params": version["params"],
        # Part of the change the user approves: which analysis tools the
        # parameters reach, and the few-shot examples (images go to the model).
        "allowed_tools": list(version["allowed_tools"]),
        "examples": [
            {
                "kind": ex["kind"],
                "ref_id": ex.get("ref_id"),
                "title": ex.get("title"),
                "caption": ex.get("caption"),
            }
            for ex in version["examples"]
        ],
    }


def detail(db: Session, user_id: int, skill_id: str) -> dict[str, Any] | None:
    """The detail page: the skill, every version (newest first) and the diff data."""
    skill = _skill_row(db, skill_id)
    if skill is None:
        return None
    rows = _versions(db, [skill["id"]]).get(skill["id"], [])
    version_ids = [row["id"] for row in rows]
    runs = _test_runs(db, version_ids)
    examples = _examples(db, version_ids)
    lesson_ids: list[str | None] = []
    attachment_ids: list[str | None] = []
    for items in examples.values():
        for ex in items:
            ref = safe_id(ex.get("ref_id"))
            (attachment_ids if ex.get("kind") == "attachment" else lesson_ids).append(ref)
    for items in runs.values():
        for run in items[:TEST_RUNS_PER_VERSION]:
            lesson_ids.extend(safe_id(e.get("lesson_id")) for e in _result_entries(run["results"]))
    lessons = _lessons(db, user_id, lesson_ids)
    attachments = _attachments(db, user_id, attachment_ids)
    current_version = skill.get("current_version")
    versions = [
        _version_view(
            row,
            current_version=current_version,
            runs=runs.get(row["id"], []),
            examples=examples.get(row["id"], []),
            lessons=lessons,
            attachments=attachments,
        )
        for row in rows
    ]
    item = library_item(skill, rows, runs)
    return {
        "skill": item,
        "versions": versions,
        "diff_versions": [diff_data(v) for v in versions],
        "default_compare": _default_compare(versions),
        "low_pass_rate_label": percent(LOW_PASS_RATE),
    }


def _default_compare(versions: list[dict[str, Any]]) -> dict[str, Any]:
    """Newest version against the current one (or the one before it)."""
    if len(versions) < 2:
        return {"from": None, "to": versions[0]["version"] if versions else None}
    newest = versions[0]
    current = next((v for v in versions if v["is_current"]), None)
    base = current if current is not None and current is not newest else versions[1]
    return {"from": base["version"], "to": newest["version"]}
