"""Timeframe discovery: turn the broker's intervals() answer into rows.

Steps (docs/phase0-research.md, section d, step 9):
1. Flatten the groups (seconds, minutes, hours, days, weeks, months) into
   ordered codes and keep only codes OpenAlgo's history endpoint accepts.
2. Upsert them as source "broker"; broker rows no longer offered are marked
   unavailable (kept, so cached bars and saved stacks still have a label).
3. W and M are always stored as source "resampled" with base D (built on our
   side from cached D bars), even when the broker lists them: a broker period
   bar is stamped at the period start and the running one would stop being
   refreshed once that stamp left the cache tail. They are available only if
   D is.
4. Check the saved default stack (M / W / D / 1H) against available rows.

Rows with source "custom" (Phase 2 user-defined timeframes) are never
overwritten by discovery, even if the broker later offers the same code;
such collisions are reported in ``DiscoveryResult.kept_custom``.

Codes follow the SDK ("1h"); the display label is "1H".
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.adapters.openalgo import exchanges
from app.adapters.openalgo.gateway import DataGateway
from app.core.markets import BROKER_INTERVALS, DB_ONLY_INTERVALS, interval_display, interval_unit
from app.db.models import Timeframe
from app.db.repositories import timeframes as timeframes_repo
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

BROKER = "broker"
RESAMPLED = "resampled"
CUSTOM = "custom"
_SORT_INDEX = {code: index for index, code in enumerate(BROKER_INTERVALS)}


@dataclass(frozen=True, slots=True)
class FlattenResult:
    codes: list[str]  # accepted, de-duplicated, in canonical order
    rejected: list[str]  # offered by the broker but not accepted by history()


@dataclass(frozen=True, slots=True)
class DiscoveryResult:
    broker_codes: list[str]
    resampled_codes: list[str]
    marked_unavailable: int
    rejected: list[str]
    missing_from_stack: list[str]
    groups: dict[str, list[str]] = field(default_factory=dict)
    kept_custom: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "broker_codes": self.broker_codes,
            "resampled_codes": self.resampled_codes,
            "marked_unavailable": self.marked_unavailable,
            "rejected": self.rejected,
            "missing_from_stack": self.missing_from_stack,
            "kept_custom": self.kept_custom,
        }


@dataclass(frozen=True, slots=True)
class StackEntry:
    code: str
    display: str
    available: bool
    source: str | None


def flatten_intervals(groups: Mapping[str, Sequence[Any]]) -> FlattenResult:
    """Ordered, validated codes from an intervals() ``data`` object.

    Codes are also checked against the group they arrived in, so a stray "D"
    under "minutes" is not trusted. Q and Y are never chartable from the
    broker (they need OpenAlgo's local database), so they are rejected.
    """
    seen: set[str] = set()
    rejected: list[str] = []
    for group in exchanges.INTERVAL_GROUPS:
        for raw in groups.get(group) or []:
            code = str(raw).strip()
            if not code or code in seen:
                continue
            ok = (
                code in BROKER_INTERVALS
                and code not in DB_ONLY_INTERVALS
                and exchanges.interval_group(code) == group
            )
            if ok:
                seen.add(code)
            elif code not in rejected:
                rejected.append(code)
    # A code offered under the wrong group but also under its own is fine.
    rejected = [code for code in rejected if code not in seen]
    if rejected:
        logger.warning("Ignored intervals the history endpoint does not accept: %s", rejected)
    return FlattenResult(codes=sorted(seen, key=_SORT_INDEX.__getitem__), rejected=rejected)


def apply_discovery(
    db: Session,
    groups: Mapping[str, Sequence[Any]],
    settings_service: SettingsService,
) -> DiscoveryResult:
    """Store the discovered timeframes and commit. Pure DB work, no network."""
    flat = flatten_intervals(groups)
    custom = {row.code for row in timeframes_repo.list_all(db) if row.source == CUSTOM}
    kept_custom: list[str] = []
    broker_codes = [code for code in flat.codes if code not in exchanges.RESAMPLABLE_FROM_D]
    for code in broker_codes:
        if code in custom:
            kept_custom.append(code)
            continue
        unit, multiplier = interval_unit(code)
        timeframes_repo.upsert(
            db,
            code,
            display=interval_display(code),
            unit=unit,
            multiplier=multiplier,
            source=BROKER,
            sort_order=_SORT_INDEX[code],
            available=True,
        )
    changed = timeframes_repo.mark_unavailable_except(db, BROKER, broker_codes)

    resampled: list[str] = []
    has_daily = "D" in flat.codes
    for code in exchanges.RESAMPLABLE_FROM_D:
        if code in custom:
            kept_custom.append(code)
            continue
        unit, multiplier = interval_unit(code)
        timeframes_repo.upsert(
            db,
            code,
            display=interval_display(code),
            unit=unit,
            multiplier=multiplier,
            source=RESAMPLED,
            base_code="D",
            sort_order=_SORT_INDEX[code],
            available=has_daily,
        )
        if has_daily:
            resampled.append(code)
    if kept_custom:
        logger.warning(
            "Discovery kept custom timeframes whose codes the broker also offers: %s",
            kept_custom,
        )

    db.flush()
    missing = missing_stack_codes(db, settings_service.default_tf_stack(db))
    db.commit()
    result = DiscoveryResult(
        broker_codes=broker_codes,
        resampled_codes=resampled,
        marked_unavailable=changed,
        rejected=flat.rejected,
        missing_from_stack=missing,
        groups={g: list(groups.get(g) or []) for g in exchanges.INTERVAL_GROUPS},
        kept_custom=kept_custom,
    )
    logger.info(
        "Timeframe discovery: %d broker, resampled %s, %d marked unavailable",
        len(broker_codes),
        resampled,
        changed,
    )
    return result


async def discover(
    db: Session, gateway: DataGateway, settings_service: SettingsService
) -> DiscoveryResult:
    """Call intervals() and store the result. Raises GatewayError on failure."""
    groups = await gateway.intervals()
    return apply_discovery(db, groups, settings_service)


def missing_stack_codes(db: Session, stack: Sequence[str]) -> list[str]:
    """Stack entries the timeframes table does not offer as available.

    The single implementation used by discovery, the dashboard, Settings and
    the timeframes JSON. Before the first discovery (empty table) nothing is
    known yet, so nothing is reported missing.
    """
    rows = timeframes_repo.list_all(db)
    if not rows:
        return []
    available = {row.code for row in rows if row.available}
    return [code for code in stack if code not in available]


def stack_status(db: Session, settings_service: SettingsService) -> list[StackEntry]:
    """The saved default stack with each entry resolved against the table."""
    rows = {row.code: row for row in timeframes_repo.list_all(db)}
    entries: list[StackEntry] = []
    for code in settings_service.default_tf_stack(db):
        row = rows.get(code)
        entries.append(
            StackEntry(
                code=code,
                display=interval_display(code),
                available=bool(row and row.available),
                source=row.source if row else None,
            )
        )
    return entries


def list_timeframes(db: Session, *, available_only: bool = False) -> list[Timeframe]:
    return timeframes_repo.list_all(db, available_only=available_only)


def timeframe_to_dict(row: Timeframe) -> dict[str, Any]:
    return {
        "code": row.code,
        "display": row.display,
        "unit": row.unit,
        "multiplier": row.multiplier,
        "source": row.source,
        "base_code": row.base_code,
        "rule_json": row.rule_json,
        "session_anchor": row.session_anchor,
        "sort_order": row.sort_order,
        "available": row.available,
        "discovered_at": row.discovered_at.isoformat() if row.discovered_at else None,
    }
